"""Unit tests for P4.1 live physical relation/column probe."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from sqlalchemy.engine import make_url

import pytest

from shared.saved_result_legality import (
    LegalityReason,
    evaluate_physical_schema_legality,
)
from shared.saved_result_physical_probe import (
    PhysicalProbeStatus,
    expected_aggregate_physical_columns,
    probe_postgresql_relation_columns,
    split_physical_table_name,
)


def test_split_physical_table_name_variants():
    assert split_physical_table_name("sales_agg") == ("public", "sales_agg")
    assert split_physical_table_name("analytics.sales_agg") == (
        "analytics",
        "sales_agg",
    )
    assert split_physical_table_name('"analytics"."sales_agg"') == (
        "analytics",
        "sales_agg",
    )
    assert split_physical_table_name("") is None


def test_expected_aggregate_physical_columns_union():
    agg = MagicMock()
    agg.columns = [
        MagicMock(physical_col_name="region"),
        MagicMock(physical_col_name="amount__sum"),
    ]
    agg.grain_physical_cols = ["region", "period"]
    assert expected_aggregate_physical_columns(agg) == {
        "region",
        "amount__sum",
        "period",
    }


@pytest.mark.asyncio
async def test_probe_reports_unavailable_when_the_session_raises():
    """Bug-10485: a probe the session cannot run (cross-database target,
    permissions, driver fault) is ``unavailable``, never an invented miss/hit.
    The production probe has no test-only branch; this is its real behaviour."""
    db = AsyncMock()
    db.begin_nested = MagicMock(return_value=AsyncMock())
    db.execute.side_effect = RuntimeError("permission denied for schema analytics")
    result = await probe_postgresql_relation_columns(db, "analytics.sales_agg")
    assert result.status is PhysicalProbeStatus.UNAVAILABLE
    assert result.columns is None
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_probe_missing_and_ok_paths():
    db = SimpleNamespace(
        begin_nested=MagicMock(return_value=AsyncMock()),
        execute=AsyncMock(side_effect=[
            SimpleNamespace(all=lambda: []),
            SimpleNamespace(all=lambda: [
                ("analytics", "sales_agg", "region"),
                ("analytics", "sales_agg", "amount__sum"),
            ]),
        ]),
    )
    missing = await probe_postgresql_relation_columns(db, "analytics.missing_agg")
    assert missing.status is PhysicalProbeStatus.MISSING
    ok = await probe_postgresql_relation_columns(db, "analytics.sales_agg")
    assert ok.status is PhysicalProbeStatus.OK
    assert ok.columns == frozenset({"region", "amount__sum"})

    schema = evaluate_physical_schema_legality(
        physical_table_name="analytics.sales_agg",
        expected_columns={"region", "amount__sum", "extra"},
        actual_columns=ok.columns,
    )
    assert not schema.ok and schema.reason == LegalityReason.PHYSICAL_SCHEMA_MISMATCH


@pytest.mark.asyncio
@pytest.mark.parametrize("target_endpoint", [
    None,
    {"host": "other-host", "port": 5432, "database": "metadata"},
    {"host": "metadata-host", "port": 5432, "database": "other-db"},
    {"host": "metadata-host", "port": 5433, "database": "metadata"},
])
async def test_bug10485_other_target_is_not_missing_on_metadata_db(target_endpoint):
    from sqlalchemy.engine import make_url

    model = SimpleNamespace(id="model-1", project_id="project-1")
    target = SimpleNamespace(project_connection_id="connection-1")
    db = AsyncMock()
    db.bind = SimpleNamespace(url=make_url("postgresql://metadata-host/metadata"))
    db.begin_nested = MagicMock(return_value=AsyncMock())
    result = MagicMock()
    result.scalar_one_or_none.return_value = target
    result.all.return_value = []
    db.execute.return_value = result
    db.get.return_value = SimpleNamespace(
        connection_type="postgresql" if target_endpoint else "bigquery",
        project_id=model.project_id, config=target_endpoint or {}, encrypted_credentials=None,
    )
    result = await probe_postgresql_relation_columns(
        db, "analytics.sales_agg", target_id="target-1", model=model,
    )
    assert result.status is PhysicalProbeStatus.UNAVAILABLE
    # Metadata reads may resolve the target; none may claim physical presence.
    assert all("information_schema" not in str(call.args[0])
               for call in db.execute.await_args_list)


@pytest.mark.asyncio
async def test_bug10485_proven_same_target_retains_missing_and_schema_checks():
    from sqlalchemy.engine import make_url

    db = AsyncMock()
    db.bind = SimpleNamespace(url=make_url("postgresql://metadata-host/metadata"))
    db.begin_nested = MagicMock(return_value=AsyncMock())
    target_result = MagicMock()
    target_result.scalar_one_or_none.return_value = SimpleNamespace(project_connection_id="connection-1")
    absent = SimpleNamespace(all=lambda: [])
    present = SimpleNamespace(all=lambda: [("analytics", "sales_agg", "region")])
    db.execute.side_effect = [target_result, absent, target_result, present]
    db.get.return_value = SimpleNamespace(
        connection_type="postgresql", project_id="project-1", encrypted_credentials=None,
        config={"host": "metadata-host", "port": 5432, "database": "metadata"},
    )
    # A connection is read through its project (load_scoped_record).
    db.scalar.return_value = db.get.return_value
    kwargs = dict(target_id="target-1", model=SimpleNamespace(id="model-1", project_id="project-1"))
    missing = await probe_postgresql_relation_columns(db, "analytics.sales_agg", **kwargs)
    assert missing.status is PhysicalProbeStatus.MISSING
    present = await probe_postgresql_relation_columns(db, "analytics.sales_agg", **kwargs)
    assert present.status is PhysicalProbeStatus.OK
    assert present.columns == frozenset({"region"})
    assert not evaluate_physical_schema_legality(
        physical_table_name="analytics.sales_agg", expected_columns={"region", "amount__sum"},
        actual_columns=present.columns,
    ).ok


@pytest.mark.asyncio
async def test_optional_probe_failure_preserves_the_callers_real_transaction():
    import uuid
    from sqlalchemy import event, text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from shared.tests.real_pg import require_real_pg_urls

    (url,) = require_real_pg_urls("TESSALLITE_ROUND_TRIP_TEST_DB_URL")
    engine = create_async_engine(url)
    schema = "g11_probe_" + uuid.uuid4().hex
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.execute(text(f'CREATE TABLE "{schema}".owned_work (id integer)'))

        def break_only_the_optional_column_probe(connection, cursor, statement, parameters, context, executemany):
            if "information_schema.columns" in statement:
                # A real PostgreSQL statement error aborts its current transaction.
                return "SELECT unavailable_column FROM pg_catalog.pg_class", ()
            return statement, parameters

        async with AsyncSession(engine) as session:
            await session.execute(text(f'INSERT INTO "{schema}".owned_work VALUES (7)'))
            event.listen(engine.sync_engine, "before_cursor_execute", break_only_the_optional_column_probe, retval=True)
            try:
                result = await probe_postgresql_relation_columns(session, f"{schema}.owned_work")
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", break_only_the_optional_column_probe)
            assert result.status is PhysicalProbeStatus.UNAVAILABLE
            assert (await session.execute(text("SELECT 42"))).scalar_one() == 42
            assert (await session.execute(text(f'SELECT id FROM "{schema}".owned_work'))).scalar_one() == 7
            await session.commit()
        async with engine.connect() as connection:
            assert (await connection.execute(text(f'SELECT id FROM "{schema}".owned_work'))).scalar_one() == 7
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("connector", "database", "expected"), [
    ("bigquery", "catalogue", PhysicalProbeStatus.UNAVAILABLE),
    ("postgresql", "other_database", PhysicalProbeStatus.UNAVAILABLE),
    ("postgresql", "catalogue", PhysicalProbeStatus.MISSING),
])
async def test_target_absence_is_probed_only_on_its_actual_database(connector, database, expected):
    """Bug-10903: successful local absence cannot describe a remote target.

    Same connector type is insufficient, and the ordinary same-database
    missing-table guard must remain effective.
    """
    target = SimpleNamespace(project_connection_id="connection-1")
    connection = SimpleNamespace(
        project_id="project-1", connection_type=connector, encrypted_credentials=None,
        config={"host": "db-host", "port": 5432, "database": database},
    )
    target_result = MagicMock()
    target_result.scalar_one_or_none.return_value = target
    absent = SimpleNamespace(all=lambda: [])
    db = SimpleNamespace(
        begin_nested=MagicMock(return_value=AsyncMock()),
        bind=SimpleNamespace(url=make_url("postgresql+asyncpg://db-host/catalogue")),
        execute=AsyncMock(side_effect=[target_result, absent]),
        get=AsyncMock(return_value=connection),
        scalar=AsyncMock(return_value=connection),
    )
    result = await probe_postgresql_relation_columns(
        db, "analytics.remote_agg", target_id="target-1", expected_project_id="project-1",
    )
    assert result.status is expected
    physical_calls = [call for call in db.execute.await_args_list if "information_schema" in str(call.args[0])]
    assert len(physical_calls) == (1 if expected is PhysicalProbeStatus.MISSING else 0)
    scoped_target_read = str(db.execute.await_args_list[0].args[0])
    assert "projects" not in scoped_target_read
    assert "models.project_id" in scoped_target_read
