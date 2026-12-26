import asyncio
import os
from datetime import datetime, timezone
from logging.config import fileConfig

from alembic import context
from alembic.util import CommandError
from sqlalchemy.ext.asyncio import create_async_engine

from shared.connector_qualify import safe_ident
from shared.db.models import AuditEvent, SystemAuditEvent, SystemBase, TenantBase
from shared.db.runtime import MigrationAuditEvent, RuntimeBase

config = context.config
if config.config_file_name is not None:
    # Migrations also run inside other processes (tenant reset, tests); the
    # default would silence every logger that process created before this.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Which schema mode are we migrating?
# MODE=system  → migrates tess_system schema (SystemBase)
# MODE=tenant  → migrates {slug}_meta schema (TenantBase), DB URL from env
# MODE=runtime → migrates the separate runtime database (RuntimeBase)
#
# NOTE: this chain has three INTENTIONAL heads — one per branch label
# (`system`, `tenant` and `runtime`), kept separate so tenant tables never land
# in tess_system and receipts never land in the model database. Each lineage
# starts with one baseline file that holds its complete structure, and later
# changes follow it. A database that is older than its baseline is refused.
# Bare `alembic upgrade head` is UNSUPPORTED and errors with "Multiple head revisions are present"; always
# target the mode-scoped head: `system@head`, `tenant@head`, or `runtime@head` (see
# model-service/src/api/admin.py:_run_alembic and scripts/reset_acme_*_tenant.py).
# Never merge different schema lineages: that would break MIGRATE_MODE schema
# isolation. A merge wholly within one lineage may reconcile applied histories
# (Bug-11889); all of its parents must share that lineage's root. See Bug-3575 /
# docs/questions/questions_alembic-two-heads-merge.md.
MODE = config.attributes.get("migrate_mode", os.environ.get("MIGRATE_MODE", "system"))
TENANT_SLUG = config.attributes.get("tenant_slug", os.environ.get("TENANT_SLUG", ""))


if MODE not in {"system", "tenant", "runtime"}:
    raise ValueError(f"Unknown MIGRATE_MODE {MODE!r}")
if MODE == "tenant" and not (TENANT_SLUG or "").strip():
    raise ValueError("MIGRATE_MODE=tenant requires TENANT_SLUG")


def _unknown_revision(head):
    return ValueError(
        f"Unknown stored revision {head!r} for MIGRATE_MODE={MODE}. This release cannot "
        "upgrade this database: it was made by a much older release, or by a newer one. "
        "Use the release that made it, or install this release with a new database."
    )


def check_lineage():
    migration = context.get_context()
    if not migration.as_sql:
        # Ledger entries must be exact IDs, never CLI aliases or abbreviated IDs.
        for head in migration.get_current_heads():
            try:
                revision = context.script.get_revision(head)
            except CommandError as exc:
                raise _unknown_revision(head) from exc
            if revision is None or revision.revision != head:
                raise _unknown_revision(head)
            if revision.branch_labels != {MODE}:
                raise ValueError(f"Stored revision {head!r} does not match MIGRATE_MODE={MODE}")

    # get_revision_argument() reduces a multi-stamp to its first revision.
    for argument in ("starting_rev", "destination_rev"):
        targets = migration.opts.get(argument)
        if not targets:
            continue
        for target in (targets if isinstance(targets, tuple) else (targets,)):
            if "@" in target and target.partition("@")[0] != MODE:
                raise ValueError(f"Revision {target} does not match MIGRATE_MODE={MODE}")
            for revision in context.script.get_revisions(target):
                if revision.branch_labels != {MODE}:
                    raise ValueError(f"Revision {revision.revision} does not match MIGRATE_MODE={MODE}")


def get_target_metadata():
    if MODE == "system":
        return SystemBase.metadata
    if MODE == "runtime":
        # Import runtime workarea ORM classes only for the separate runtime
        # lineage so Alembic's metadata and the explicit runtime migrations
        # describe the same tables without loading runtime settings for the
        # system/tenant branches.
        from shared.db.runtime_workarea_contracts import (  # noqa: F401
            WorkareaCapacity,
            WorkareaGeneration,
        )

        return RuntimeBase.metadata
    return TenantBase.metadata


def get_database_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        from shared.config.settings import get_settings
        s = get_settings()
        url = (
            s.RUNTIME_MIGRATION_DATABASE_URL
            if MODE == "runtime"
            else s.SYSTEM_DATABASE_URL
        )
    if not url:
        if MODE == "runtime":
            raise RuntimeError(
                "A runtime migration requires RUNTIME_MIGRATION_DATABASE_URL"
            )
        raise RuntimeError("DATABASE_URL is not configured")
    return url


def run_migrations_offline() -> None:
    url = get_database_url()
    context.configure(
        url=url,
        target_metadata=get_target_metadata(),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_schemas=True,
    )
    check_lineage()
    with context.begin_transaction():
        context.run_migrations()


def _audit_upgrade(connection, schema, actor, previous):
    """Use the locked Alembic connection, including for first-time upgrades."""
    table = {
        "system": SystemAuditEvent.__table__,
        "tenant": AuditEvent.__table__,
        "runtime": MigrationAuditEvent.__table__,
    }[MODE]
    values = dict(
        timestamp=datetime.now(timezone.utc),
        actor_email=actor,
        target_name=schema,
        detail={"from": list(previous), "to": list(context.get_context().get_current_heads())},
    )
    if MODE != "runtime":
        values.update(action="schema.migrate", severity="critical", target_type="schema")
    statement = table.insert()
    if MODE == "tenant":
        # Never fall back to an identically named table later on search_path.
        statement = statement.execution_options(schema_translate_map={None: schema})
    connection.execute(statement, values)


def do_run_migrations(connection):
    import sqlalchemy

    if MODE == "system":
        schema = "tess_system"
    elif MODE == "runtime":
        # Runtime is a separate logical database.  Keep the migration ledger
        # and receipt table in the dedicated receipts namespace rather than
        # pretending they are model/tenant data.
        schema = "receipts"
    else:
        schema = f"{TENANT_SLUG}_meta"

    # A runner that dies (killed at its time limit, or crashed) must not keep the
    # schema lock while its last statement runs on: Postgres checks the client
    # every MIGRATION_CLIENT_CHECK_INTERVAL and aborts, releasing the lock, so
    # the next upgrade in the queue starts at once.
    connection.execute(
        sqlalchemy.text("SELECT set_config('client_connection_check_interval', :v, false)"),
        {"v": os.environ.get("MIGRATION_CLIENT_CHECK_INTERVAL", "2s")},
    )

    # Serialize the whole migration transaction per schema. The admin API can
    # launch Alembic from multiple replicas, and neither CREATE SCHEMA IF NOT
    # EXISTS nor Alembic's version-row update is concurrency-safe by itself.
    # Waiting for the lock has no limit: upgrades queue, one at a time.
    connection.execute(
        sqlalchemy.text(
            "SELECT pg_advisory_xact_lock(hashtextextended(:lock_name, 0))"
        ),
        {"lock_name": f"tessallite:alembic:{schema}"},
    )

    context.configure(
        connection=connection,
        target_metadata=get_target_metadata(),
        include_schemas=True,
        version_table_schema=schema,
    )
    check_lineage()

    # Ensure the target schema exists before Alembic tries to use it.
    # Double-quote the identifier so slugs containing hyphens (allowed by
    # TenantCreate's slug pattern ^[a-z0-9_-]+$) survive the DDL. The
    # schema name itself is derived from env vars, not SQL literals, and
    # SystemTenant.slug is validated by the pydantic pattern upstream.
    quoted_schema = safe_ident(schema)
    connection.execute(sqlalchemy.text(f"CREATE SCHEMA IF NOT EXISTS {quoted_schema}"))
    connection.execute(sqlalchemy.text(f"SET search_path TO {quoted_schema}, public"))

    # Bug-8748: migrations write snapshot-owned tables (model_settings, joins,
    # model_versions) outside any query-router request scope, so they never
    # carry the LOCK_STATEMENT_TAG that the runtime model-write guard expects.
    # The guard therefore false-positives on every such write: an ERROR per
    # statement in ``warn`` mode, and a hard ModelWriteWithoutLockError that
    # aborts the upgrade in ``strict`` mode.
    #
    # Exempting is correct rather than merely convenient: the per-schema
    # advisory lock taken above already serialises this transaction against
    # every other migration runner, and a migration legitimately rewrites this
    # state wholesale — which is exactly the case the guard's own module
    # docstring lists as a valid non-holder ("migrations, seeding, restore
    # tooling"). The exemption is scoped to this connection and unwound on
    # exit, so it cannot leak to runtime sessions.
    from shared.db.model_write_lock_guard import connection_write_exempt

    with connection_write_exempt(connection, "alembic migration"):
        with context.begin_transaction():
            actor = os.environ.get("MIGRATION_AUDIT_ACTOR")
            if actor is not None:
                previous = context.get_context().get_current_heads()
            context.run_migrations()
            if actor is not None:
                _audit_upgrade(connection, schema, actor, previous)


async def run_migrations_online() -> None:
    url = get_database_url()
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
            await connection.commit()
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
elif config.attributes.get("connection") is not None:
    do_run_migrations(config.attributes["connection"])
else:
    asyncio.run(run_migrations_online())
