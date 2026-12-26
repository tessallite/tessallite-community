"""P4.1 — live physical relation/column probe for saved-result pre-select.

Authority: ``work/tessallite-2-0-migration-plan.md`` P4.1.  Working-table
selection-time checks remain P4.2; this helper only supports aggregate/pocket
candidates whose physical table is readable on the session's database
(typically same-DB deployments and disposable PG proofs).

Probe outcomes
--------------
* ``ok`` — relation exists; ``columns`` is the live column-name set.
* ``missing`` — relation unambiguously absent (fail closed at planning).
* ``unavailable`` — permissions/network/cross-database; leave to scan-time
  missing-relation fallback rather than inventing a miss.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any

from sqlalchemy import column, select, table, tuple_
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)
_LOCAL_RELATION = object()


class PhysicalProbeStatus(str, Enum):
    OK = "ok"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class PhysicalProbeResult:
    status: PhysicalProbeStatus
    columns: frozenset[str] | None = None

    @classmethod
    def ok(cls, columns: set[str] | frozenset[str]) -> "PhysicalProbeResult":
        return cls(status=PhysicalProbeStatus.OK, columns=frozenset(columns))

    @classmethod
    def missing(cls) -> "PhysicalProbeResult":
        return cls(status=PhysicalProbeStatus.MISSING, columns=None)

    @classmethod
    def unavailable(cls) -> "PhysicalProbeResult":
        return cls(status=PhysicalProbeStatus.UNAVAILABLE, columns=None)


def split_physical_table_name(
    physical_table_name: str,
    *,
    default_schema: str | None = None,
) -> tuple[str, str] | None:
    """Split ``schema.table`` (optional quotes) into (schema, table)."""
    raw = (physical_table_name or "").strip()
    if not raw:
        return None
    # Strip simple PostgreSQL quotes.
    parts = []
    buf = []
    in_quote = False
    for ch in raw:
        if ch == '"':
            in_quote = not in_quote
            continue
        if ch == "." and not in_quote:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    parts = [p for p in parts if p]
    if len(parts) == 1:
        schema = (default_schema or "public").strip() or "public"
        return schema, parts[0]
    if len(parts) >= 2:
        return parts[-2], parts[-1]
    return None


async def probe_postgresql_relation_columns(
    db: AsyncSession,
    physical_table_name: str,
    *,
    default_schema: str | None = None,
    target_id: Any = _LOCAL_RELATION,
    expected_project_id: Any = None,
    model: Any = None,
) -> PhysicalProbeResult:
    """Probe a relation on this session's database.

    A materialised target supplies its identity and owning project. Only a
    proven matching PostgreSQL endpoint may use local absence/schema evidence.
    Local runtime callers omit that target context and probe their own database.
    """
    split = split_physical_table_name(
        physical_table_name, default_schema=default_schema
    )
    if split is None:
        return PhysicalProbeResult.missing()
    schema_name, table_name = split
    try:
        # An optional probe must not abort the caller's transaction.
        async with db.begin_nested():
            if target_id is not _LOCAL_RELATION or expected_project_id is not None or model is not None:
                if not await _session_can_inspect_target(db, target_id, expected_project_id, model=model):
                    return PhysicalProbeResult.unavailable()
            return (await _read_relation_columns(db, {split}))[split]
    except Exception as exc:
        # Cross-database target, permissions, or driver fault: do not invent a
        # miss. Recorded (Bug-10485) so a driver fault is diagnosable.
        logger.debug(
            "physical probe unavailable for %s.%s (%s)",
            schema_name, table_name, type(exc).__name__, exc_info=True,
        )
        return PhysicalProbeResult.unavailable()


async def _session_can_inspect_target(
    db: AsyncSession, target_id: Any, expected_project_id: Any, *, model: Any = None,
) -> bool:
    """Use existing connection owners to prove the optional probe's scope."""
    if model is not None:
        model_project_id = getattr(model, "project_id", None)
        if expected_project_id is not None and model_project_id != expected_project_id:
            return False
        expected_project_id = model_project_id
    if target_id is _LOCAL_RELATION or target_id is None or expected_project_id is None:
        return False
    url = _session_postgresql_url(db)
    if url is None:
        return False

    from shared.connection_scope import resolve_endpoint_connection
    from shared.db.models import DataTarget, Model

    statement = (
        select(DataTarget)
        .join(Model, Model.id == DataTarget.model_id)
        .where(DataTarget.id == target_id, Model.project_id == expected_project_id)
    )
    if model is not None:
        statement = statement.where(DataTarget.model_id == model.id)
    target = (await db.execute(statement)).scalar_one_or_none()
    if target is None:
        return False
    connection = await resolve_endpoint_connection(
        db, target, expected_project_id=expected_project_id,
    )
    return await _connection_uses_session_database(db, connection, url)


def _session_postgresql_url(db: AsyncSession) -> URL | None:
    bind = getattr(db, "bind", None)
    url = getattr(bind, "url", None) or getattr(getattr(bind, "engine", None), "url", None)
    if not isinstance(url, URL) or url.get_backend_name() != "postgresql":
        return None
    if not url.host or not url.database:
        return None
    # A URL's query can override/multiply its endpoints. Do not treat its
    # ordinary host field as proof in that unsupported shape.
    if any(key in url.query for key in ("host", "port", "database", "dbname")):
        return None
    return url


async def _connection_uses_session_database(db: AsyncSession, connection: Any, url: URL) -> bool:
    from shared.artifact_target_binding import resolve_connection_target_db_endpoint
    from shared.schemas.connection_type import normalize_connection_type

    if normalize_connection_type(str(connection.connection_type or "")) != "postgresql":
        return False
    endpoint = await resolve_connection_target_db_endpoint(connection, tenant_session=db)
    return endpoint == {
        "host": url.host,
        "port": url.port or 5432,
        "database": url.database,
    }


async def _read_relation_columns(
    db: AsyncSession, names: set[tuple[str, str]],
) -> dict[tuple[str, str], PhysicalProbeResult]:
    """Read relation existence and visible columns in one catalogue statement."""
    if not names:
        return {}
    relations = table(
        "tables", column("table_schema"), column("table_name"), schema="information_schema",
    )
    columns = table(
        "columns", column("table_schema"), column("table_name"), column("column_name"),
        schema="information_schema",
    )
    relation_key = tuple_(relations.c.table_schema, relations.c.table_name)
    column_key = tuple_(columns.c.table_schema, columns.c.table_name)
    statement = (
        select(relations.c.table_schema, relations.c.table_name, columns.c.column_name)
        .select_from(relations.outerjoin(columns, relation_key == column_key))
        .where(relation_key.in_(sorted(names)))
    )
    found: dict[tuple[str, str], set[str]] = {}
    for schema, name, col in (await db.execute(statement)).all():
        present_columns = found.setdefault((schema, name), set())
        if col is not None:
            present_columns.add(str(col))
    return {
        name: PhysicalProbeResult.ok(found[name]) if name in found else PhysicalProbeResult.missing()
        for name in names
    }


async def probe_artifact_relation_columns(
    db: AsyncSession, artifacts: list[Any], model: Any,
) -> dict[Any, PhysicalProbeResult]:
    """Probe one model's candidate set using one target read and one catalogue read.

    This runs inside the aggregate matcher's savepoint. A database error must
    reach that boundary, while a target outside this session's database remains
    uninspectable here. No evidence is reused across decisions.
    """
    from shared.connection_scope import resolve_model_target_connections

    probes = {}
    relations = {}
    for artifact in artifacts:
        name = split_physical_table_name(
            artifact.physical_table_name, default_schema=getattr(artifact, "target_schema", None),
        )
        if name is None:
            probes[artifact.id] = PhysicalProbeResult.missing()
        else:
            probes[artifact.id] = PhysicalProbeResult.unavailable()
            if getattr(artifact, "target_id", None) is not None:
                relations[artifact.id] = (artifact.target_id, name)
    url = _session_postgresql_url(db)
    if not relations or url is None or getattr(model, "project_id", None) is None:
        return probes

    connections = await resolve_model_target_connections(
        db, target_ids={target_id for target_id, _ in relations.values()},
        model_id=model.id, expected_project_id=model.project_id,
    )
    local_targets = set()
    local_connections: dict[Any, bool] = {}
    for target_id, connection in connections.items():
        if connection.id not in local_connections:
            try:
                local_connections[connection.id] = await _connection_uses_session_database(
                    db, connection, url,
                )
            except SQLAlchemyError:
                raise
            except Exception:
                logger.debug("Target endpoint could not be verified for physical inspection", exc_info=True)
                local_connections[connection.id] = False
        if local_connections[connection.id]:
            local_targets.add(target_id)
    local_relations = {
        artifact_id: name for artifact_id, (target_id, name) in relations.items()
        if target_id in local_targets
    }
    results = await _read_relation_columns(db, set(local_relations.values()))
    probes.update({artifact_id: results[name] for artifact_id, name in local_relations.items()})
    return probes


def expected_aggregate_physical_columns(aggregate: Any) -> set[str]:
    """Declared physical columns from ORM aggregate metadata."""
    names: set[str] = set()
    for col in getattr(aggregate, "columns", None) or []:
        name = getattr(col, "physical_col_name", None)
        if name and str(name).strip():
            names.add(str(name).strip())
    grain_phys = getattr(aggregate, "grain_physical_cols", None) or []
    for name in grain_phys:
        if name and str(name).strip():
            names.add(str(name).strip())
    return names


__all__ = [
    "PhysicalProbeResult",
    "PhysicalProbeStatus",
    "expected_aggregate_physical_columns",
    "probe_artifact_relation_columns",
    "probe_postgresql_relation_columns",
    "split_physical_table_name",
]
