"""Protected demo source configuration shared by the reseed adapters."""
from __future__ import annotations

import os
from urllib.parse import unquote, urlsplit

DEMO_SCHEMAS = (
    "modely_source", "modely_target", "onboarding_source", "onboarding_target",
    "inventory_source", "inventory_target",
)


def demo_source_dsn(explicit: str | None = None) -> str:
    dsn = (explicit if explicit is not None else os.environ.get("TESSALLITE_DEMO_SOURCE_DSN", "")).strip()
    if not dsn:
        raise ValueError("Set TESSALLITE_DEMO_SOURCE_DSN to a dedicated demo database role; no system database fallback is allowed")
    dsn = dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
    try:
        parsed = urlsplit(dsn)
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid demo source address or port") from None
    if parsed.scheme not in {"postgresql", "postgres"} or not parsed.username or not parsed.hostname or not parsed.path.strip("/"):
        raise ValueError("The demo source DSN must name a PostgreSQL host, database and dedicated role")
    if parsed.query or parsed.fragment:
        raise ValueError("The demo source DSN must not override connection fields through URL options")
    if not port or not parsed.password:
        raise ValueError("The demo source DSN requires an explicit nonzero port and password")
    return dsn


def demo_source_credentials(dsn: str) -> dict:
    """Use the same explicit credentials for source loading, discovery and import."""
    parsed = urlsplit(demo_source_dsn(dsn))
    return {
        "host": parsed.hostname,
        "port": parsed.port,
        "database": unquote(parsed.path.lstrip("/")),
        "username": unquote(parsed.username),
        "password": unquote(parsed.password),
    }


def compatibility_source_credentials() -> dict:
    """An unconfigured compatibility source stays a placeholder on import."""
    from shared.config.runtime_secrets import read_required_secret

    name = "TESSALLITE_COMPAT_DEMO_SOURCE_DSN"
    if not (os.environ.get(name) or os.environ.get(name + "_FILE")):
        return {}
    credentials = demo_source_credentials(read_required_secret(name))
    system_database = unquote(urlsplit(os.environ["SYSTEM_DATABASE_URL"]).path.lstrip("/"))
    if credentials["database"] in {"postgres", system_database, "tessallite_system", "tessallite_runtime"}:
        raise ValueError("Compatibility demo requires its separate external fixture database")
    return credentials


async def validate_demo_source(conn, *, role: str | None = None, schemas=DEMO_SCHEMAS) -> None:
    """Refuse credentials with authority beyond demo schemas before any write.

    CREATE on this database is needed by the schema-reloading adapter. It does
    not grant access to other schemas. Cluster powers, role membership, database
    ownership and access to application tables outside the demo are refused.
    """
    unsafe = await conn.fetchval("""
        WITH principal AS (SELECT COALESCE($2::text, current_user::text)::name AS name)
        SELECT NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = principal.name AND rolcanlogin)
        OR EXISTS (
            SELECT 1 FROM pg_roles WHERE rolname = principal.name
              AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
        ) OR EXISTS (
            SELECT 1 FROM pg_roles WHERE rolname <> principal.name
              AND pg_has_role(principal.name, oid, 'MEMBER')
        ) OR EXISTS (
            SELECT 1 FROM pg_database WHERE datdba = (SELECT oid FROM pg_roles WHERE rolname = principal.name)
        ) OR EXISTS (
            SELECT 1 FROM pg_namespace n
            WHERE n.nspname <> ALL($1::text[])
              AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
              AND has_schema_privilege(principal.name, n.oid, 'CREATE')
        ) OR EXISTS (
            SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname <> ALL($1::text[])
              AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
              AND CASE WHEN c.relkind = 'S'
                  THEN has_sequence_privilege(principal.name, c.oid, 'USAGE,SELECT,UPDATE')
                  WHEN c.relkind IN ('r','p','v','m','f')
                  THEN (has_table_privilege(principal.name, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                     OR has_any_column_privilege(principal.name, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES'))
                  ELSE false END
        )
        FROM principal
    """, list(schemas), role)
    if unsafe:
        raise ValueError("Refusing demo source role: privileges extend beyond the dedicated demo schemas")


async def verify_source_access(conn, source_schemas, target_schemas) -> None:
    """Refuse a demo role that cannot read every source table or build into its targets.

    Discovery lists only the columns of tables the connected role may use, so a
    missing grant leaves a model with no source columns.
    """
    missing = await conn.fetchval("""
        SELECT NOT has_database_privilege(current_database(), 'CONNECT')
            OR NOT has_database_privilege(current_database(), 'CREATE')
            OR EXISTS (
                SELECT 1 FROM unnest($1::text[] || $2::text[]) AS s(name)
                WHERE to_regnamespace(s.name) IS NULL
                   OR NOT has_schema_privilege(to_regnamespace(s.name)::oid, 'USAGE')
            ) OR EXISTS (
                SELECT 1 FROM unnest($2::text[]) AS s(name)
                WHERE NOT has_schema_privilege(to_regnamespace(s.name)::oid, 'CREATE')
            ) OR EXISTS (
                SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = ANY($1::text[]) AND c.relkind IN ('r','p','v','m','f')
                  AND NOT has_table_privilege(c.oid, 'SELECT')
            )
    """, list(source_schemas), list(target_schemas))
    if missing:
        raise ValueError("The demo source role cannot read the loaded sources or build into the target schemas")


async def check_demo_source(dsn: str) -> None:
    import asyncpg

    conn = await asyncpg.connect(demo_source_dsn(dsn))
    try:
        await validate_demo_source(conn)
    finally:
        await conn.close()


def acme_reserved_roles(values, system_url):
    """Acme is a checkout-only adapter. Use the installation's role resolver."""
    from deploy.local.bootstrap_demo_source import DEMO_ROLE as native_role
    from deploy.local.bootstrap_runtime_db import runtime_role_names
    from deploy.local.seed_demo import DEMO_ROLE as installer_role

    reserved = runtime_role_names(values) | runtime_role_names(os.environ)
    reserved.update((native_role, installer_role, unquote(urlsplit(system_url).username or "")))
    for config in (values, os.environ):
        reserved.update(config.get(key) for key in ("PGUSER", "POSTGRES_USER"))
    return reserved


def acme_login(source, endpoint, reserved):
    if source["username"] in reserved:
        raise ValueError("expected a role dedicated to this reseed")
    return dict(endpoint, user=source["username"], password=source["password"])


async def authorize_acme_source(source, bundle):
    """Check the actual login before any Acme tenant writes, keeping its product address."""
    import asyncpg
    from pathlib import Path
    from deploy.local.seed_demo import (
        SOURCE_SCHEMAS, local_connection_ids, local_target_schemas, validate_target_schemas,
    )
    from deploy.dotenv_codec import read_compose_env
    from shared.config.runtime_secrets import read_required_secret

    system_url = read_required_secret("SYSTEM_DATABASE_URL")
    system = urlsplit(system_url)
    env_file = Path(os.environ.get("ENV_FILE") or Path(__file__).resolve().parents[1] / ".env")
    values = read_compose_env(env_file) if env_file.is_file() else {}
    endpoint = {key: source[key] for key in ("host", "port", "database")}
    if source["host"] == "postgres":
        if source["port"] != 5432 or source["database"] != unquote(system.path.lstrip("/")):
            raise ValueError("Acme source does not match the system service")
        if system.hostname not in {"localhost", "127.0.0.1", "::1", "postgres"}:
            raise ValueError("Cannot resolve the local PostgreSQL service")
        endpoint.update(host=system.hostname, port=system.port or 5432)
    login = acme_login(source, endpoint, acme_reserved_roles(values, system_url))
    targets = local_target_schemas(bundle, local_connection_ids(bundle))
    validate_target_schemas(targets)
    reader = await asyncpg.connect(**login)
    try:
        await validate_demo_source(reader, schemas=(*SOURCE_SCHEMAS, *targets))
    finally:
        await reader.close()
