"""Each database lineage builds the structure the code expects, on real PostgreSQL.

A lineage starts with a baseline that holds its complete structure. The tests
run the production migration runner and check that a new database has every table
and column the ORM reads, that running it again changes nothing, and that a
database made by an older release is refused without a change.
"""
from __future__ import annotations

import logging
import os
import pathlib
import uuid
from contextlib import contextmanager

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from shared.db.models import Model, Project, SystemBase, TenantBase
from shared.db.model_write_lock_guard import connection_write_exempt
from shared.db import runtime_workarea_contracts  # noqa: F401  (registers the work area tables)
from shared.db.runtime import RuntimeBase

_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
_MIGRATIONS_DIR = pathlib.Path(__file__).resolve().parents[1] / "db" / "migrations"

pytestmark = pytest.mark.skipif(not _URL, reason="requires PostgreSQL")


def _database_state(connection):
    """Every relation, column, index and constraint, and every row."""
    definitions = connection.exec_driver_sql("""
        WITH relations AS (
            SELECT c.oid, n.nspname, c.relname, c.relkind
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
        )
        SELECT nspname, relname, relkind::text,
               CASE WHEN relkind IN ('i', 'I') THEN pg_get_indexdef(oid) END
        FROM relations
        UNION ALL
        SELECT nspname, relname, a.attname,
               concat_ws(':', a.attnum, a.atttypid, a.atttypmod, a.attnotnull,
                         pg_get_expr(d.adbin, d.adrelid))
        FROM relations r JOIN pg_attribute a ON a.attrelid = r.oid
        LEFT JOIN pg_attrdef d ON d.adrelid = r.oid AND d.adnum = a.attnum
        WHERE a.attnum > 0 AND NOT a.attisdropped
        UNION ALL
        SELECT nspname, relname, c.conname, pg_get_constraintdef(c.oid)
        FROM relations r JOIN pg_constraint c ON c.conrelid = r.oid
    """)
    rows = {
        table: connection.exec_driver_sql(
            f"SELECT row_to_json(t)::text FROM {table} t ORDER BY 1"
        ).scalars().all()
        for table in connection.exec_driver_sql("""
            SELECT relid::regclass::text FROM pg_stat_xact_user_tables WHERE n_tup_ins > 0
        """).scalars()
    }
    return set(definitions), rows


def _missing_from_database(connection, base, schema):
    """ORM tables and columns that the migrated schema does not have."""
    inspector = sa.inspect(connection)
    missing = {}
    for table in base.metadata.tables.values():
        # The runtime tables name their own schemas; the others use the lineage's.
        owner = table.schema or schema
        stored = (
            {column["name"] for column in inspector.get_columns(table.name, schema=owner)}
            if inspector.has_table(table.name, schema=owner) else set()
        )
        if absent := {column.name for column in table.columns} - stored:
            missing[f"{owner}.{table.name}"] = sorted(absent)
    return missing


@contextmanager
def _lineage(mode):
    """A private database and the production migration runner for one lineage."""
    # The fixed system and runtime schemas need a private database.
    url = sa.engine.make_url(_URL).set(drivername="postgresql+psycopg2")
    database = f"retry_{uuid.uuid4().hex}"
    admin = sa.create_engine(url, isolation_level="AUTOCOMMIT", poolclass=sa.pool.NullPool)
    engine = sa.create_engine(url.set(database=database), poolclass=sa.pool.NullPool)
    with admin.connect() as control:
        control.exec_driver_sql(f"CREATE DATABASE {database}")
        try:
            with engine.connect() as db, connection_write_exempt(db, "alembic migration"):
                config = Config()
                config.set_main_option("script_location", str(_MIGRATIONS_DIR))
                config.attributes.update(connection=db, migrate_mode=mode, tenant_slug="retry")
                yield db, config
        finally:
            control.exec_driver_sql(f"DROP DATABASE {database}")


@pytest.mark.parametrize("stored", [True, False])
def test_the_old_kpi_names_are_reported_and_removed(caplog, stored):
    """Bug-19539: a database from the baseline upgrades with and without stored names."""
    table = "retry_meta.xmla_legacy_kpi_publications"
    with _lineage("tenant") as (db, config):
        command.upgrade(config, "0338_persona_users")
        if stored:
            project, model = uuid.uuid4(), uuid.uuid4()
            db.execute(sa.insert(Project.__table__.to_metadata(sa.MetaData(), schema="retry_meta")).values(
                id=project, display_name="P", slug="p"))
            db.execute(sa.insert(Model.__table__.to_metadata(sa.MetaData(), schema="retry_meta")).values(
                id=model, project_id=project, display_name="M", slug="m", seed="s"))
            db.exec_driver_sql(f"INSERT INTO {table} VALUES ('{model}', '{{}}')")
        db.commit()
        for run in ("first", "repeated"):
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="alembic.runtime.migration"):
                command.upgrade(config, "tenant@head")
            reports = [r.getMessage() for r in caplog.records if "KPI member names" in r.getMessage()]
            assert len(reports) == int(stored and run == "first")
            assert not reports or "1 model(s)" in reports[0]
            assert db.exec_driver_sql(f"SELECT to_regclass('{table}')").scalar_one() is None
            db.exec_driver_sql("UPDATE retry_meta.alembic_version SET version_num = '0338_persona_users'")
            db.commit()


@pytest.mark.parametrize(("mode", "schema", "base"), [
    ("system", "tess_system", SystemBase),
    ("tenant", "retry_meta", TenantBase),
    ("runtime", "receipts", RuntimeBase),
])
def test_a_lineage_builds_repeats_and_refuses_an_older_database(monkeypatch, mode, schema, base):
    """Guards Bug-9133, Bug-13999 and Bug-14452."""
    with _lineage(mode) as (db, config):
        command.upgrade(config, f"{mode}@head")
        assert _missing_from_database(db, base, schema) == {}
        built = _database_state(db)
        command.upgrade(config, f"{mode}@head")
        assert _database_state(db) == built

        # An interrupted first run can leave the structure without its record.
        ledger = f"{schema}.alembic_version"
        head = db.exec_driver_sql(f"SELECT version_num FROM {ledger}").scalar_one()
        db.exec_driver_sql(f"DELETE FROM {ledger}")
        command.upgrade(config, f"{mode}@head")
        assert _database_state(db)[0] == built[0]
        assert db.exec_driver_sql(f"SELECT version_num FROM {ledger}").scalar_one() == head

        db.exec_driver_sql(f"UPDATE {ledger} SET version_num = '0265_older_release'")
        older = _database_state(db)
        with pytest.raises(ValueError, match="cannot upgrade this database"):
            command.upgrade(config, f"{mode}@head")
        assert _database_state(db) == older
