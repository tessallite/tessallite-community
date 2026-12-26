"""Bug-8473 — re-pointing a target or a connection invalidates its caches.

The shared primitive is unit-tested in ``tessallite/tests/unit/
test_artifact_target_binding.py``. This file pins the WIRING, which is the half
that silently rots: a control-plane writer that computes the right thing and
never calls it leaves the exposure fully open while every unit test stays green.

The exposure: an aggregate or pocket names its cache by
``(target_schema, physical_table_name)``, which identifies a table only WITHIN a
database. A modeller re-pointing ``DataTarget.project_connection_id``, or an
admin editing that connection's endpoint, changes which database those names
resolve to. If the new database holds a same-named table, the cache serves ITS
rows — and under row-level security the injected predicate is evaluated against
that foreign table's column, so a row the principal's policy never covered comes
back.

Test escape: no test asserted that a target/connection edit took the caches
built on the old location out of the serving pool. Tier: T1.
"""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from shared.db.models import DataTarget
from shared.schemas.pydantic_models import DataTargetUpdate

from .conftest import FakeResult
from .result_fakes import FakeScalarResult


def _target(conn_id):
    t = DataTarget(
        id=uuid.uuid4(),
        model_id=uuid.uuid4(),
        project_connection_id=conn_id,
        target_type="postgresql",
        display_name="warehouse target",
        config={"schema": "analytics"},
    )
    now = datetime.now(timezone.utc)
    t.created_at = now
    t.updated_at = now
    return t


class _DB:
    """Fake session that answers ``get`` per ENTITY TYPE.

    Bug-8922: this used to return the SAME row for every class, so the handler
    could not be run against the real connector-authority validator
    (``_validate_target_connection``, which fetches the ProjectConnection
    through this same session). The validator was stubbed with a bare
    ``AsyncMock()`` instead, and its return value carried a MOCK
    ``connection_type`` — which no comparison can match, so every target test
    in this file died on a 422 ``target_connection_type_mismatch`` long before
    reaching the invalidation it exists to assert. Answering by class lets the
    real validator run, which removes the stub and its drift entirely.
    """

    def __init__(self, entity, *rows):
        self._rows = {type(row): row for row in (entity, *rows)}
        self.committed = False
        # ORDER log, so "same transaction as the edit" is asserted rather than
        # assumed: an invalidation moved after ``commit()`` is a DIFFERENT
        # transaction, and ``committed is True`` alone cannot see that.
        self.events: list[str] = []
        self.added: list = []

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        return None

    def register(self, row):
        self._rows[type(row)] = row
        return row

    async def get(self, cls, _id, **kwargs):
        return self._rows.get(cls)

    async def scalar(self, stmt):
        from shared.tests.scoped_records import scoped_scalar

        return await scoped_scalar(self)(stmt)

    async def scalars(self, _statement):
        return FakeScalarResult()

    async def commit(self):
        self.events.append("commit")
        self.committed = True

    async def refresh(self, _obj):
        return None


def _tenant_db(db):
    async def _gen(_tenant_id):
        yield db
    return _gen


def _connection_row(conn_id, project_id, connection_type):
    """A real ProjectConnection row for the connection a target resolves to.

    ``DataTarget.target_type`` is legacy descriptive metadata; the CONNECTION
    is the connector authority, and the product rejects on purpose a target
    whose label disagrees with it. A faithful stand-in therefore agrees —
    ``connection_type`` is DERIVED from the target under test rather than
    hardcoded, so changing the fixture's connector cannot silently
    reintroduce the 422 this file used to die on.
    """
    from shared.db.models import ProjectConnection

    c = ProjectConnection(
        id=conn_id,
        project_id=project_id,
        display_name="warehouse",
        connection_type=connection_type,
        encrypted_credentials=None,
        config=(
            {"project_id": "fixture-project"}
            if connection_type == "bigquery"
            else {"host": "db-a", "database": "warehouse"}
        ),
    )
    now = datetime.now(timezone.utc)
    c.created_at = now
    c.updated_at = now
    return c


async def _call_update_target(db, target, body, *, connection_type=None):
    from src.api import targets as targets_mod

    project_id = uuid.uuid4()
    model = types.SimpleNamespace(id=target.model_id, project_id=project_id)
    # The EFFECTIVE connection + connector label the write resolves to — the
    # body's when the edit supplies one, otherwise what is already on the row.
    # Mirrors ``update_target``'s own effective-value resolution. The real
    # ``_validate_target_connection`` reads the row back off this same session;
    # only the project/model scope check above it is stubbed.
    updates = body.model_dump(exclude_unset=True)
    effective_conn_id = (
        updates.get("project_connection_id") or target.project_connection_id
    )
    effective_type = updates.get("target_type") or target.target_type
    db.register(_connection_row(effective_conn_id, project_id, connection_type or effective_type))

    async def _record(*_a, **_kw):
        db.events.append("invalidate")
        return (1, 2)

    with patch.object(targets_mod, "get_tenant_db", _tenant_db(db)), \
         patch.object(targets_mod, "lock_artifact_storage_rows", AsyncMock()), \
         patch.object(
             targets_mod, "ensure_model_in_project", AsyncMock(return_value=model)
         ), \
         patch.object(
             targets_mod, "invalidate_artifacts_for_target",
             AsyncMock(side_effect=_record),
         ) as invalidate:
        await targets_mod.update_target(
            project_id=project_id,
            model_id=target.model_id,
            target_id=target.id,
            body=body,
            current_user=types.SimpleNamespace(
                tenant_id="acme", email="m@x", raw_token="t"
            ),
        )
    return invalidate, db


@pytest.mark.asyncio
async def test_rebinding_a_target_to_another_connection_invalidates_its_caches():
    target = _target(uuid.uuid4())
    db = _DB(target)
    invalidate, db = await _call_update_target(
        db, target, DataTargetUpdate(project_connection_id=uuid.uuid4())
    )

    invalidate.assert_awaited_once()
    assert invalidate.await_args.args[1] == target.id
    # Same transaction as the edit: a reader can never see the new location with
    # artifacts built against the old one. Assert the ORDER, not merely that a
    # commit happened — an invalidation moved after ``commit()`` still leaves
    # ``committed is True`` while opening exactly the window this guards.
    assert db.committed is True
    assert db.events == ["invalidate", "commit"], (
        "the invalidation must be AWAITED and must run inside the same "
        f"transaction as the edit; observed {db.events}"
    )
    # Bug-13781: moving the target's storage is recorded with who did it.
    [record] = db.added
    assert (record.action, record.target_id) == ("target.update", target.id)
    assert record.actor_email == "m@x"
    assert record.detail["fields"] == ["project_connection_id"]
    assert record.detail["location_changed"] is True


@pytest.mark.asyncio
async def test_changing_the_target_config_invalidates_its_caches():
    """``config`` carries the schema / BigQuery dataset the cache table is
    qualified with, so editing it re-points the table exactly like a connection
    swap does."""
    target = _target(uuid.uuid4())
    invalidate, _ = await _call_update_target(
        _DB(target), target, DataTargetUpdate(config={"schema": "analytics_eu"})
    )
    invalidate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("updates", [
    {"display_name": "renamed"},
    {"target_type": "hadoop_spark"},
])
async def test_a_non_routing_edit_does_not_invalidate(updates):
    """Renaming a target or updating its connector alias preserves its caches (Bug-14669)."""
    target = _target(uuid.uuid4())
    target.target_type = "jdbc"
    invalidate, db = await _call_update_target(
        _DB(target), target, DataTargetUpdate(**updates), connection_type="hadoop_spark",
    )
    invalidate.assert_not_awaited()
    # The edit itself must still have landed. Without this, a handler that
    # silently did NOTHING would satisfy ``assert_not_awaited`` too, and this
    # test would be asserting the absence of a call it never reached.
    assert db.events == ["commit"], f"observed {db.events}"
    for key, value in updates.items():
        assert getattr(target, key) == value
    [record] = db.added
    assert record.detail["location_changed"] is False


@pytest.mark.asyncio
async def test_rewriting_the_config_with_an_equal_value_does_not_invalidate():
    target = _target(uuid.uuid4())
    invalidate, db = await _call_update_target(
        _DB(target), target, DataTargetUpdate(config={"schema": "analytics"})
    )
    invalidate.assert_not_awaited()
    assert db.events == ["commit"], f"observed {db.events}"


@pytest.mark.asyncio
@pytest.mark.parametrize(("prior", "namespace", "expected"), [
    ({"schema": "legacy"}, "new", {"schema": "new"}),
    ({"dataset": "current", "schema": "legacy"}, "new", {"dataset": "new", "schema": "legacy"}),
    ({"dataset": "current", "schema": "legacy"}, None, {}),
])
async def test_updating_the_bigquery_namespace_keeps_unedited_config(prior, namespace, expected):
    """A namespace edit changes the effective dataset and preserves other options."""
    target = _target(uuid.uuid4())
    target.target_type = "bigquery"
    target.config = {**prior, "options": {"region": "eu"}}
    invalidate, db = await _call_update_target(
        _DB(target), target, DataTargetUpdate(storage_namespace=namespace),
    )

    assert target.config == {**expected, "options": {"region": "eu"}}
    invalidate.assert_awaited_once()
    assert db.events == ["invalidate", "commit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["project_connection_id", "display_name"])
async def test_target_patch_rejects_null_for_required_fields(key):
    from fastapi import HTTPException

    target = _target(uuid.uuid4())
    db = _DB(target)
    with pytest.raises(HTTPException) as failure:
        await _call_update_target(db, target, DataTargetUpdate(**{key: None}))
    assert failure.value.status_code == 422
    assert db.events == []


# ---------------------------------------------------------------------------
# The connection side — one edit re-points every target that resolves through it
# ---------------------------------------------------------------------------

def _connection():
    from shared.db.models import ProjectConnection

    c = ProjectConnection(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        display_name="warehouse",
        connection_type="postgresql",
        encrypted_credentials=None,
        config={"host": "db-a", "database": "warehouse"},
    )
    now = datetime.now(timezone.utc)
    c.created_at = now
    c.updated_at = now
    return c


async def _call_update_connection(conn, body):
    from src.api import connections as connections_mod

    db = _DB(conn)
    with patch.object(connections_mod, "get_tenant_db", _tenant_db(db)), \
         patch.object(connections_mod, "enforce_demo_source_locked", AsyncMock()), \
         patch.object(connections_mod, "audit_required", AsyncMock()), \
         patch.object(
             connections_mod, "invalidate_artifacts_for_connection",
             AsyncMock(return_value=(3, 4)),
         ) as invalidate, \
         patch.object(
             connections_mod, "model_ids_for_source_connection",
             AsyncMock(return_value=[]),
         ):
        await connections_mod.update_connection(
            project_id=conn.project_id,
            connection_id=conn.id,
            body=body,
            current_user=types.SimpleNamespace(
                tenant_id="acme", email="a@x", raw_token="t"
            ),
        )
    return invalidate, db


@pytest.mark.asyncio
async def test_moving_a_connection_endpoint_invalidates_every_dependent_cache():
    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _connection()
    invalidate, db = await _call_update_connection(
        conn, ConnectionUpdate(config={"host": "db-b", "database": "warehouse"})
    )

    invalidate.assert_awaited_once()
    assert db.committed is True
    assert invalidate.await_args.args[1] == conn.id


@pytest.mark.asyncio
async def test_renaming_a_connection_does_not_invalidate():
    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _connection()
    invalidate, _ = await _call_update_connection(
        conn, ConnectionUpdate(display_name="warehouse (prod)")
    )
    invalidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_changing_the_connection_time_zone_invalidates_every_dependent_cache():
    """Constitution 4.18: periods in a cache were cut in the old time zone."""
    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _connection()
    invalidate, db = await _call_update_connection(
        conn, ConnectionUpdate(config={"host": "db-a", "database": "warehouse", "time_zone": "Europe/London"})
    )

    invalidate.assert_awaited_once()
    assert "time zone changed" in invalidate.await_args.kwargs["reason"]
    assert db.committed is True


@pytest.mark.asyncio
async def test_an_edit_that_can_change_behaviour_clears_the_measured_profile():
    """Constitution 4.17: measured again only by a test or adding it as a source."""
    from shared.connection_behaviour import PROFILE_CONFIG_KEY
    from shared.schemas.pydantic_models import ConnectionUpdate

    profile = {"version": 1, "results": {"case_eq": "0"}}
    renamed = _connection()
    renamed.config = {**renamed.config, PROFILE_CONFIG_KEY: profile}
    await _call_update_connection(renamed, ConnectionUpdate(display_name="warehouse (prod)"))
    resent = _connection()
    resent.config = {**resent.config, PROFILE_CONFIG_KEY: profile}
    await _call_update_connection(resent, ConnectionUpdate(config={"host": "db-a", "database": "warehouse"}))
    moved = _connection()
    moved.config = {**moved.config, PROFILE_CONFIG_KEY: profile}
    await _call_update_connection(moved, ConnectionUpdate(config={"host": "db-b", "database": "warehouse"}))

    assert renamed.config[PROFILE_CONFIG_KEY] == profile
    assert resent.config[PROFILE_CONFIG_KEY] == profile
    assert moved.config == {"host": "db-b", "database": "warehouse"}


@pytest.mark.asyncio
async def test_a_time_zone_the_database_cannot_set_is_refused_before_any_change():
    from fastapi import HTTPException

    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _connection()
    conn.connection_type = "sqlserver"
    with pytest.raises(HTTPException) as refused:
        await _call_update_connection(conn, ConnectionUpdate(config={"host": "db-a", "time_zone": "UTC"}))

    assert refused.value.status_code == 422
    assert "cannot set a session time zone" in refused.value.detail
    assert conn.config == {"host": "db-a", "database": "warehouse"}


# ---------------------------------------------------------------------------
# The SOURCE side (Bug-8602) — re-pointing DataSource.project_connection_id
# ---------------------------------------------------------------------------
#
# Round-2 review finding: this lever shipped with a STATIC guard only
# (``_awaited_calls_in`` in tessallite/tests/unit/test_artifact_target_binding.py),
# which proves a call NAME appears somewhere inside ``update_source`` and
# nothing else. Four mutations were verified GREEN under it and RED here:
# dropping the ``await``; inverting the ``_conn_before != ...`` condition;
# moving the call after ``db.commit()``; passing ``source_id`` instead of
# ``model_id``. Each one silently leaves every already-built aggregate and
# pocket of the model serving rows materialised from the PREVIOUS database
# while the source-route fallback for the same query reads the new one.
#
# Test escape: the target lever had this behavioural wiring test from Bug-8473;
# the source lever got only the static guard. Guard: the three tests below.
# Tier: T1.

def _source(model_id, conn_id):
    from shared.db.models import DataSource

    s = DataSource(
        id=uuid.uuid4(),
        model_id=model_id,
        project_connection_id=conn_id,
        source_type="postgresql",
        display_name="sales warehouse",
        default_schema="public",
        config={},
    )
    now = datetime.now(timezone.utc)
    s.created_at = now
    s.updated_at = now
    return s


class _OrderedDB(_DB):
    """``_DB`` plus ``execute``. The ORDER log lives on ``_DB`` itself — the
    target lever needs it too (Bug-8922), and "a call moved after ``commit()``
    is a different transaction" is exactly the mutation a static guard cannot
    see."""

    async def execute(self, _stmt):
        # Bug-8602 round 2: the re-point handler also enumerates any OTHER
        # model whose tables read through this DataSource. No such row exists
        # in these fixtures, so an empty result is the faithful answer.
        return FakeResult([])


async def _call_update_source(source, body):
    from src.api import sources as sources_mod

    db = _OrderedDB(source)

    async def _record(*_a, **_kw):
        db.events.append("invalidate")
        return (1, 2)

    invalidate = AsyncMock(side_effect=_record)
    with patch.object(sources_mod, "get_tenant_db", _tenant_db(db)), \
         patch.object(sources_mod, "ensure_model_in_project", AsyncMock()), \
         patch.object(sources_mod, "acquire_model_definition_lock", AsyncMock()), \
         patch.object(sources_mod, "_validate_source_connection", AsyncMock(
             return_value=types.SimpleNamespace(id=uuid.uuid4(), connection_type="postgresql"),
         )), \
         patch.object(sources_mod, "audit_required", AsyncMock()), \
         patch.object(sources_mod, "invalidate_artifacts_for_model", invalidate):
        await sources_mod.update_source(
            project_id=uuid.uuid4(),
            model_id=source.model_id,
            source_id=source.id,
            body=body,
            current_user=types.SimpleNamespace(
                tenant_id="acme", email="m@x", raw_token="t"
            ),
        )
    return invalidate, db


@pytest.mark.asyncio
async def test_repointing_a_source_invalidates_the_models_caches():
    from shared.schemas.pydantic_models import DataSourceUpdate

    model_id = uuid.uuid4()
    source = _source(model_id, uuid.uuid4())
    invalidate, db = await _call_update_source(
        source, DataSourceUpdate(project_connection_id=uuid.uuid4())
    )

    invalidate.assert_awaited_once()
    # Scoped on the MODEL: neither ProjectConnection row changed, so a
    # connection-keyed invalidator structurally cannot see this edit.
    assert invalidate.await_args.args[1] == model_id
    assert db.events == ["invalidate", "commit"], (
        "the invalidation must be AWAITED and must run inside the same "
        f"transaction as the edit; observed {db.events}"
    )


@pytest.mark.parametrize("change", ["connection", "schema", "config", "display_name"])
@pytest.mark.asyncio
async def test_locked_source_allows_renaming_but_preserves_the_binding(monkeypatch, change):
    from fastapi import HTTPException
    from shared.schemas.pydantic_models import DataSourceUpdate

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", "acme")
    conn_id = uuid.uuid4()
    source = _source(uuid.uuid4(), conn_id)
    update = {
        "connection": {"project_connection_id": uuid.uuid4()},
        "schema": {"default_schema": "another_schema"},
        "config": {"config": {"dataset": "another_dataset"}},
        "display_name": {"display_name": "renamed"},
    }[change]
    body = DataSourceUpdate(**update)
    if change == "display_name":
        await _call_update_source(source, body)
        assert source.display_name == "renamed"
    else:
        with pytest.raises(HTTPException) as exc:
            await _call_update_source(source, body)
        assert exc.value.status_code == 403

    assert (source.project_connection_id, source.default_schema, source.config) == (conn_id, "public", {})


@pytest.mark.asyncio
async def test_a_non_routing_source_edit_does_not_invalidate():
    """Over-invalidation costs every aggregate on the model a rebuild."""
    from shared.schemas.pydantic_models import DataSourceUpdate

    source = _source(uuid.uuid4(), uuid.uuid4())
    invalidate, _ = await _call_update_source(
        source, DataSourceUpdate(display_name="renamed")
    )
    invalidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_rewriting_the_same_source_connection_does_not_invalidate():
    from shared.schemas.pydantic_models import DataSourceUpdate

    conn_id = uuid.uuid4()
    source = _source(uuid.uuid4(), conn_id)
    invalidate, _ = await _call_update_source(
        source, DataSourceUpdate(project_connection_id=conn_id)
    )
    invalidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_repoint_widens_invalidation_to_every_model_reading_the_source():
    """Round-2 finding 3's ``also_models`` shipped with no assertion at all.

    ``ModelTable.source_id`` carries no composite FK back to
    ``(model_id, source_id)``, so a legacy/imported table CAN read another
    model's DataSource — a state ``model_ids_for_source_connection`` already
    declares it must catch. A re-point handler scoped only on the DataSource's
    OWNING model leaves the borrowing model's aggregates and pockets serving
    rows materialised from the previous database.

    Test escape: deleting ``also_models=`` from update_source was GREEN under
    every shipped test (round-3 review, mutation-verified). Tier: T1.
    """
    from shared.schemas.pydantic_models import DataSourceUpdate
    from src.api import sources as sources_mod

    model_id = uuid.uuid4()
    borrowing_model_id = uuid.uuid4()
    # Bug-19111: its draft no longer reads the source, its deployed version does.
    deployed_borrower_id = uuid.uuid4()
    source = _source(model_id, uuid.uuid4())
    db = _OrderedDB(source)
    invalidate = AsyncMock(return_value=(0, 1))
    with patch.object(sources_mod, "get_tenant_db", _tenant_db(db)), \
         patch.object(sources_mod, "ensure_model_in_project", AsyncMock()), \
         patch.object(sources_mod, "acquire_model_definition_lock", AsyncMock()), \
         patch.object(sources_mod, "_validate_source_connection", AsyncMock(
             return_value=types.SimpleNamespace(id=uuid.uuid4(), connection_type="postgresql"),
         )), \
         patch.object(sources_mod, "audit_required", AsyncMock()), \
         patch.object(
             sources_mod, "model_ids_reading_source",
             AsyncMock(return_value=[model_id, borrowing_model_id]),
         ), \
         patch.object(sources_mod, "_deployed_models_reading_source", AsyncMock(
             return_value=[{"model_id": str(deployed_borrower_id), "reports": []}],
         )), \
         patch.object(sources_mod, "_repoint_confirmation_token", return_value="confirmed"), \
         patch.object(sources_mod, "invalidate_artifacts_for_model", invalidate):
        await sources_mod.update_source(
            project_id=uuid.uuid4(),
            model_id=model_id,
            source_id=source.id,
            body=DataSourceUpdate(
                project_connection_id=uuid.uuid4(), confirm_repoint=True, confirm_repoint_token="confirmed",
            ),
            current_user=types.SimpleNamespace(
                tenant_id="acme", email="m@x", raw_token="t"
            ),
        )

    invalidate.assert_awaited_once()
    assert {borrowing_model_id, deployed_borrower_id} <= set(
        invalidate.await_args.kwargs.get("also_models") or ()
    ), (
        "the re-point handler must invalidate every model whose tables read "
        "through this DataSource, not only the DataSource's owning model"
    )


# ---------------------------------------------------------------------------
# Bug-10474 — the query-router's ORDINARY result cache on a connection move
# ---------------------------------------------------------------------------
#
# Test escape: the Bug-8473/8602 wiring tests above assert only the artifact
# invalidation. The result cache key carries no source identity, so a model
# reading through the moved connection kept serving results read from the OLD
# database until the cache TTL. Tier: T2.

async def _call_update_connection_recording_eviction(conn, body, model_ids):
    from src.api import connections as connections_mod

    db = _DB(conn)

    async def _evict(model_id, tenant_id):
        db.events.append(f"evict:{model_id}:{tenant_id}")

    with patch.object(connections_mod, "get_tenant_db", _tenant_db(db)), \
         patch.object(connections_mod, "enforce_demo_source_locked", AsyncMock()), \
         patch.object(connections_mod, "audit_required", AsyncMock()), \
         patch.object(
             connections_mod, "invalidate_artifacts_for_connection",
             AsyncMock(return_value=(0, 0)),
         ), \
         patch.object(
             connections_mod, "model_ids_for_source_connection",
             AsyncMock(return_value=list(model_ids)),
         ) as reading_models, \
         patch.object(connections_mod, "_evict_query_router_cache", _evict):
        await connections_mod.update_connection(
            project_id=conn.project_id,
            connection_id=conn.id,
            body=body,
            current_user=types.SimpleNamespace(
                tenant_id="acme", email="a@x", raw_token="t"
            ),
        )
    return reading_models, db


@pytest.mark.asyncio
async def test_moving_a_connection_evicts_the_result_cache_of_every_reading_model():
    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _connection()
    m1, m2 = uuid.uuid4(), uuid.uuid4()
    reading_models, db = await _call_update_connection_recording_eviction(
        conn, ConnectionUpdate(config={"host": "db-b", "database": "warehouse"}),
        [m1, m2],
    )

    assert reading_models.await_args.args[0] == conn.id
    # Evicted AFTER the commit: evicting first lets a query re-cache a result
    # from the old location before the move is visible.
    assert db.events == ["commit", f"evict:{m1}:acme", f"evict:{m2}:acme"]


@pytest.mark.asyncio
async def test_renaming_a_connection_does_not_evict_the_result_cache():
    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _connection()
    reading_models, db = await _call_update_connection_recording_eviction(
        conn, ConnectionUpdate(display_name="warehouse (prod)"), [uuid.uuid4()],
    )
    reading_models.assert_not_awaited()
    assert db.events == ["commit"]
