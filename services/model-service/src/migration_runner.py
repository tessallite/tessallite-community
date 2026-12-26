"""Alembic subprocess execution and safe diagnostics, independent of HTTP."""
from __future__ import annotations

import logging
import os
import re
import subprocess
import time

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.db.pooling import internal_server_settings
from shared.db.tenant_readiness import ensure_tenant_schema_ready

logger = logging.getLogger(__name__)

# Alembic and SQLAlchemy include the connection URL in some driver failures.
# Keep the diagnostic while replacing the complete database URL token. Database
# user, host, port, database name, query parameters, and password are all
# sensitive and are not needed to identify the failing migration.
_DSN_PATTERN = re.compile(
    r"\b(?:postgres(?:ql)?|mysql|mariadb|mssql|oracle|redshift|snowflake|sqlite)"
    r"(?:\+[a-z0-9_.-]+)?://[^\s\"'<>]+",
    re.IGNORECASE,
)
_REDACTED_DSN = "<redacted-dsn>"


def redact_dsn(text: str) -> str:
    """Replace database DSN tokens in operator-facing text."""
    return _DSN_PATTERN.sub(_REDACTED_DSN, text)


class AlembicMigrationError(RuntimeError):
    """A failed Alembic subprocess with safe diagnostics for callers."""

    def __init__(
        self,
        *,
        phase: str,
        tenant_slug: str,
        target_revision: str,
        stderr: str,
    ) -> None:
        self.phase = phase
        self.tenant_slug = tenant_slug or "<system>"
        self.target_revision = target_revision
        self.redacted_stderr = redact_dsn(stderr.strip()) or "<empty>"
        super().__init__(
            f"Alembic migration failed phase={self.phase} "
            f"tenant={self.tenant_slug} target={self.target_revision} "
            f"stderr={self.redacted_stderr}"
        )


class MigrationDeadlineExceeded(TimeoutError):
    """The request budget expired with no active Alembic child."""


# Cloud Run uses tessallite/shared/, local dev uses shared/
ALEMBIC_INI_CANDIDATES = [
    "tessallite/shared/db/migrations/alembic.ini",  # Cloud Run
    "shared/db/migrations/alembic.ini",              # Local dev
]


def find_alembic_ini() -> str:
    """Find the alembic.ini file, checking multiple possible locations."""
    for candidate in ALEMBIC_INI_CANDIDATES:
        if os.path.exists(candidate):
            return candidate
    raise FileNotFoundError(
        f"alembic.ini not found in any of: {ALEMBIC_INI_CANDIDATES}"
    )


async def tenant_schema_at_head(*, tenant_slug: str, database_url: str) -> bool:
    """Verify a no-op through the readiness owner; uncertainty still upgrades.

    This is a fresh authoritative read under the existing schema lock, never a
    cached deployment marker. A short-lived connection avoids retaining one
    pool per tenant in the startup process or admin migration path.
    """
    try:
        engine = create_async_engine(
            database_url,
            poolclass=NullPool,
            connect_args={"server_settings": internal_server_settings(get_settings())},
        )
        try:
            schema = engine.dialect.identifier_preparer.quote_schema(f"{tenant_slug}_meta")
            await ensure_tenant_schema_ready(
                engine, tenant_slug=tenant_slug, quoted_schema=schema,
                operation="tenant migration no-op verification",
            )
        finally:
            await engine.dispose()
    except Exception as exc:
        # The normal migration owner retains its failure/redaction semantics.
        # Never skip an upgrade because this preliminary check was unavailable.
        logger.info("tenant migration still required tenant=%s probe=%s",
                    tenant_slug, type(exc).__name__)
        return False
    return True


def migration_timeout_seconds() -> int:
    return int(system_snapshot_get("control.admin_timeout"))


def run_alembic(
    mode: str, tenant_slug: str = "", database_url: str = "", *, deadline: float | None = None,
    actor: str | None = None,
) -> dict:
    """Run Alembic upgrade for the correct branch in a subprocess."""
    env = {**os.environ, "MIGRATE_MODE": mode}
    env.pop("MIGRATION_AUDIT_ACTOR", None)
    if actor is not None:
        if not actor.strip():
            raise ValueError("Missing migration actor")
        env["MIGRATION_AUDIT_ACTOR"] = actor
    if tenant_slug:
        env["TENANT_SLUG"] = tenant_slug
    if database_url:
        env["DATABASE_URL"] = database_url

    # Target the correct branch head so system, tenant, and runtime migrations
    # are independent (0001 is system, 0002 is tenant, 0229 is runtime).
    target = f"{mode}@head"

    alembic_ini = find_alembic_ini()
    remaining = migration_timeout_seconds() if deadline is None else deadline - time.monotonic()
    if remaining <= 0:
        raise MigrationDeadlineExceeded()
    result = subprocess.run(
        ["python", "-m", "alembic", "-c", alembic_ini, "upgrade", target],
        capture_output=True,
        text=True,
        env=env,
        timeout=remaining,
    )

    if result.returncode != 0:
        error = AlembicMigrationError(
            phase=mode,
            tenant_slug=tenant_slug,
            target_revision=target,
            stderr=result.stderr,
        )
        logger.error(
            "Alembic migration failed phase=%s tenant=%s target=%s stderr=%s",
            error.phase,
            error.tenant_slug,
            error.target_revision,
            error.redacted_stderr,
        )
        raise error

    return {"status": "ok", "mode": mode, "output": result.stdout.strip()}

