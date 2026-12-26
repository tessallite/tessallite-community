"""Durable post-commit cleanup for deleted aggregate and pocket tables.

Bug-8140 requires an outbox because target DDL cannot participate in the tenant
metadata transaction.  Deletion schedules detached rows while model/target/
connection metadata still exists; API callers attempt them only after commit,
and the scheduler retries any pending/failed rows.  ``DROP TABLE IF EXISTS`` is
idempotent, and every target statement stays behind ``execute_source_ddl`` plus
``quote_table_ref``.

Bug-10534: a failed row is retried with a capped exponential backoff, not every
minute.  A failure that retrying the same detached snapshot cannot cure (a
connection with no resolvable host) parks the row: ``failed`` with no
``next_attempt_at`` and the reason in ``error_message``.  The scheduler skips a
parked row; an explicit re-drive (``drain_physical_cleanup_tasks`` with its
``task_ids``, or resetting it to ``pending``) attempts it again once the
configuration is fixed.
"""
from __future__ import annotations

import logging
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Iterable
from uuid import UUID, uuid4

from sqlalchemy import and_, event, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from shared.artifact_target_binding import (
    ArtifactTargetExecutionConnection, freeze_target_execution_connection,
    resolve_connection_target_db_endpoint,
)
from shared.config.settings import get_settings
from shared.config.source_db import MissingConnectionHostError
from shared.connector_qualify import quote_table_ref
from shared.db.models import AggregateDefinition, NamedQueryArtifact, PhysicalCleanupTask, PocketDefinition
from shared.materialization.status import AWAITING_REVIEW, DISABLED, PENDING, RETIRED
from shared.schemas.domains.tenants_projects import _validate_non_sensitive_config, credential_preview
from shared.schemas.connection_type import normalize_connection_type
from shared.source_executor import execute_source_ddl
from shared.webhooks.redact import scrub_url_from_text

logger = logging.getLogger(__name__)

_SESSION_NAMED_CLEANUP = "manual_cleanup_named_queries"
_SESSION_TASK_IDS = "physical_cleanup_task_ids"
_TRANSACTION_MANUAL_CLEANUP_AGGREGATES = "_manual_cleanup_aggregates"
_TRANSACTION_MANUAL_CLEANUP_NAMED_QUERIES = "_manual_cleanup_named_queries"
RETRYABLE_STATUSES = ("pending", "failed")
# Preserve the stored request names so existing outbox rows remain executable.
REFRESH_CANDIDATE = "aggregate_refresh_candidate"
REFRESH_SUPERSEDED = "aggregate_refresh_superseded"
POCKET_TTL_EVICTION = "pocket_ttl_eviction"
TARGET_REPOINT = "target_repoint"
PARKED_REASON_PREFIX = "Not retried automatically until re-driven: "


def _retry_delay(attempts: int) -> timedelta:
    """Base delay doubled after each failed attempt, up to the cap (defaults:
    1, 2, 4, ... minutes, capped at six hours; Bug-10598 settings)."""
    settings = get_settings()
    base = timedelta(seconds=settings.PHYSICAL_CLEANUP_RETRY_BASE_SECONDS)
    cap = timedelta(seconds=settings.PHYSICAL_CLEANUP_RETRY_MAX_SECONDS)
    return min(base * 2 ** min(max(attempts, 1) - 1, 16), cap)


class PhysicalCleanupIdentityError(RuntimeError):
    """A physical artifact exists but its detached target cannot be proven."""


# Failures that retrying the same detached snapshot cannot cure.
_NON_RETRYABLE_ERRORS: tuple[type[BaseException], ...] = (
    MissingConnectionHostError, PhysicalCleanupIdentityError,
)


_CLAIM_LEASE_MARGIN_SECONDS = 300


def _claim_lease() -> timedelta:
    """How long a claimed task stays not-due while its DROP runs (Bug-13236)."""
    from shared.config.ddl_timeout import get_effective_ddl_timeout_seconds

    return timedelta(seconds=get_effective_ddl_timeout_seconds() + _CLAIM_LEASE_MARGIN_SECONDS)


def _remember_task(db: AsyncSession, task_id: UUID) -> None:
    info = getattr(db, "info", None)
    if isinstance(info, dict):
        info.setdefault(_SESSION_TASK_IDS, []).append(task_id)


def pop_scheduled_cleanup_task_ids(db: AsyncSession) -> list[UUID]:
    """Return and clear cleanup IDs scheduled in the caller's transaction."""
    info = getattr(db, "info", None)
    if not isinstance(info, dict):
        return []
    return list(info.pop(_SESSION_TASK_IDS, []))


def manual_cleanup_aggregates(db: AsyncSession) -> list[dict[str, object]]:
    """Return unproven aggregate tables retained by this delete transaction."""
    transaction = db.sync_session.get_transaction()
    return list(getattr(transaction, _TRANSACTION_MANUAL_CLEANUP_AGGREGATES, []))


def delete_cleanup_detail(db: AsyncSession, aggregates: list[dict]) -> dict:
    """Collect the retained identities before the required deletion audit."""
    detail = {"manual_cleanup_aggregates": aggregates} if aggregates else {}
    info = getattr(db, "info", None)
    named = info.pop(_SESSION_NAMED_CLEANUP, []) if isinstance(info, dict) else []
    if named:
        detail[_SESSION_NAMED_CLEANUP] = named
    return detail


def _remember_manual_cleanup_aggregate(
    db: AsyncSession, *, model_id: UUID, definition: object,
    recorded_connection_identity: dict[str, str] | None = None,
    current_connection_identity: dict[str, str] | None = None,
) -> None:
    transaction = db.sync_session.get_transaction()
    if transaction is None:
        raise RuntimeError("Manual cleanup record requires a metadata transaction")
    records = getattr(transaction, _TRANSACTION_MANUAL_CLEANUP_AGGREGATES, None)
    if records is None:
        records = []
        setattr(transaction, _TRANSACTION_MANUAL_CLEANUP_AGGREGATES, records)
    record = {
        "tenant": str(db.info.get("tenant_id") or "unknown"),
        "model_id": str(model_id),
        "aggregate_id": str(definition.id),
        "target_schema": getattr(definition, "target_schema", None),
        "physical_table_name": str(definition.physical_table_name),
    }
    if recorded_connection_identity is not None:
        record["recorded_connection_identity"] = recorded_connection_identity
        record["current_connection_identity"] = current_connection_identity
    records.append(record)


async def record_retired_aggregate_manual_cleanup(
    db: AsyncSession, *, definition: object, reason: str,
    recorded_connection_identity: dict[str, str] | None = None,
    current_connection_identity: dict[str, str] | None = None,
) -> None:
    """Atomically record an unproven retired table, then warn after commit."""
    from shared.audit.logger import audit_required

    _remember_manual_cleanup_aggregate(
        db, model_id=definition.model_id, definition=definition,
        recorded_connection_identity=recorded_connection_identity,
        current_connection_identity=current_connection_identity,
    )
    record = manual_cleanup_aggregates(db)[-1]
    definition.physical_table_manual_cleanup_at = datetime.now(timezone.utc)
    try:
        await audit_required(
            db, action="aggregate.manual_cleanup_required", severity="critical",
            target_type="aggregate", target_id=definition.id,
            target_name=definition.physical_table_name,
            detail={"reason": reason, "manual_cleanup_aggregates": [record]},
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise


def log_manual_cleanup_aggregates(records: Iterable[dict[str, object]]) -> None:
    """Warn only after the metadata mutation has committed."""
    for record in records:
        logger.warning(
            "Manual aggregate table cleanup required after retirement or deletion: "
            "tenant=%s model=%s aggregate=%s schema=%s table=%s",
            record["tenant"], record["model_id"], record["aggregate_id"],
            record["target_schema"] or "unknown", record["physical_table_name"],
        )


@event.listens_for(Session, "after_commit")
def _log_committed_manual_cleanup_aggregates(session: Session) -> None:
    transaction = session.get_transaction()
    if transaction is not None and not session.in_nested_transaction():
        log_manual_cleanup_aggregates(
            getattr(transaction, _TRANSACTION_MANUAL_CLEANUP_AGGREGATES, [])
        )
        for record in getattr(transaction, _TRANSACTION_MANUAL_CLEANUP_NAMED_QUERIES, []):
            logger.warning(
                "Manual Named Query table cleanup required after a storage move or deletion: "
                "tenant=%s model=%s named_query=%s schema=%s table=%s",
                record["tenant"], record["model_id"], record["named_query_id"],
                record["target_schema"] or "unknown", record["physical_table_name"],
            )


async def _task_from_resolved_identity(
    *,
    artifact_kind: str,
    artifact_id: UUID,
    model_id: UUID,
    requested_by: str,
    resolved: tuple[object, str, str, str],
    db: AsyncSession,
) -> PhysicalCleanupTask:
    connection, connector, target_schema, qualified_table = resolved
    connection = freeze_target_execution_connection(connection)
    config = deepcopy(getattr(connection, "config", None) or {})
    # ProjectConnection.config is a plaintext, API-visible NON-secret bag.  Do
    # not extend the lifetime of a malformed legacy secret: fail the metadata
    # delete transaction rather than copying it outside the credential envelope.
    config = _validate_non_sensitive_config(config) or {}
    # A detached task must not consult mutable storage defaults when it runs.
    # Use the same endpoint owner as materialisation and persist only its
    # non-secret address. Credentials still take their normal precedence.
    if normalize_connection_type(connector) in ("postgresql", "redshift"):
        endpoint = await resolve_connection_target_db_endpoint(connection, tenant_session=db)
        config.update(endpoint)
    return PhysicalCleanupTask(
        id=uuid4(),
        artifact_kind=artifact_kind,
        artifact_id=UUID(str(artifact_id)),
        model_id=UUID(str(model_id)),
        project_id=UUID(str(getattr(connection, "project_id"))),
        connection_id=UUID(str(getattr(connection, "id"))),
        connection_type=str(connector),
        connection_display_name=str(
            getattr(connection, "display_name", None) or "deleted connection"
        ),
        encrypted_credentials=bytes(
            getattr(connection, "encrypted_credentials", None) or b""
        ),
        connection_config=config,
        target_schema=str(target_schema or ""),
        qualified_table_name=str(qualified_table),
        requested_by=requested_by,
        status="pending",
        attempts=0,
        next_attempt_at=datetime.now(timezone.utc),
    )


async def refresh_table_cleanup_location(
    db: AsyncSession, connection: object, connector: str, target: object,
    schema: str, table: str, *, schema_override: str | None,
) -> tuple[object, str, str, str]:
    """Resolve the prospective build location before creating any storage."""
    if connector == "bigquery":
        from shared.config.source_db import (
            resolve_aggregate_target_defaults, resolve_connection_bq_project, resolve_target_schema,
        )

        defaults = await resolve_aggregate_target_defaults(
            tenant_session=db, project_id=connection.project_id,
        )
        ref = resolve_target_schema(
            connector, target.config or {}, defaults, schema_override=schema_override,
            connection_bq_project=resolve_connection_bq_project(connection),
        )
        return connection, connector, ref.schema, ref.qualified_table(table)
    return connection, connector, schema, f"{schema}.{table}" if schema else table


async def schedule_table_physical_cleanup(
    db: AsyncSession,
    *,
    artifact_kind: str,
    artifact_id: UUID,
    model_id: UUID,
    resolved: tuple[object, str, str, str],
    requested_by: str,
) -> UUID:
    """Record the drop of one resolved table in the caller's transaction.

    Bug-13236: a table that must go while the caller holds locks (an evicted
    pocket build) is dropped after the commit by the outbox instead of under
    those locks. ``resolved`` is ``(connection, connector, schema,
    qualified_table)`` as the owning resolver produced it.
    """
    task = await _task_from_resolved_identity(
        artifact_kind=artifact_kind,
        artifact_id=artifact_id,
        model_id=model_id,
        requested_by=requested_by,
        resolved=resolved,
        db=db,
    )
    db.add(task)
    _remember_task(db, task.id)
    return task.id


async def schedule_model_physical_cleanup(
    db: AsyncSession,
    *,
    model_id: UUID,
    aggregate_definitions: Iterable[object],
    pocket_definitions: Iterable[object],
    named_query_artifacts: Iterable[object] = (),
    requested_by: str,
) -> list[UUID]:
    """Persist complete detached cleanup identity inside a delete transaction.

    A definition with physical storage needs a proven target identity before a
    DROP is scheduled. A built aggregate with no provable location is left in
    place and reported for manual cleanup when its metadata is deleted.
    Other unresolved storage identities still fail the deletion transaction.

    F-013-07: Named Query artifacts are the third materialised family (after
    aggregates and pockets). Their physical table must be scheduled for drop on
    model/project delete too, or a deleted model leaves an orphan NQ table on the
    target. Their resolver needs the owning ``model_id`` because a
    ``NamedQueryArtifact`` carries no model_id of its own.
    """
    from shared.aggregate_table_ops import (
        AggregateBuildLocationUnproven, resolve_aggregate_physical_table,
    )
    from shared.db.models import AggregateRefreshRun
    from shared.pocket.refresh import pocket_storage_is_absent, resolve_pocket_physical_table

    # Capture the names before the cascade removes their owners. Keep this
    # request-local report separate from the durable cleanup credentials.
    info = getattr(db, "info", None)
    report = info.setdefault("deleted_model_tables", {}) if isinstance(info, dict) else {}
    tables = report.setdefault(model_id, {})
    task_ids: list[UUID] = []
    for artifact_kind, definitions, resolver in (
        ("aggregate", aggregate_definitions, resolve_aggregate_physical_table),
        ("pocket", pocket_definitions, resolve_pocket_physical_table),
    ):
        for definition in definitions:
            if artifact_kind == "aggregate":
                recorded_binding = getattr(definition, "built_for_storage_binding", None)
                if recorded_binding == {}:
                    # Ownership of the previous table was transferred to the outbox.
                    continue
                # Exports can carry storage_bytes into unbuilt definitions.
                # Size alone does not prove a build on this model's target.
                has_completed_build_evidence = (
                    getattr(definition, "status", None) == "fresh"
                    or any(getattr(definition, field, None) is not None for field in (
                        "agg_row_count", "last_refreshed_at", "active_refresh_run_id",
                        "physical_table_manual_cleanup_at",
                    ))
                )
                if not has_completed_build_evidence and recorded_binding is None:
                    has_completed_build_evidence = bool(await db.scalar(select(exists().where(
                        AggregateRefreshRun.aggregate_definition_id == definition.id,
                        AggregateRefreshRun.status == AggregateRefreshRun.STATUS_COMPLETED,
                    ))))
                if (
                    not has_completed_build_evidence
                    and recorded_binding is None
                    and getattr(definition, "status", None) in (PENDING, DISABLED, RETIRED, AWAITING_REVIEW)
                ):
                    # Proposals and imports can carry a proposed table name
                    # without ever writing a table on this model's target.
                    continue
                try:
                    if (
                        has_completed_build_evidence
                        and recorded_binding is None
                        and getattr(definition, "physical_table_name", None)
                        and getattr(definition, "physical_table_purged_at", None) is None
                    ):
                        raise AggregateBuildLocationUnproven(
                            f"Aggregate {definition.id} has no recorded build location"
                        )
                    resolved = await resolver(
                        definition, db, raise_on_unproven_location=True,
                    )
                except AggregateBuildLocationUnproven as exc:
                    if requested_by == TARGET_REPOINT:
                        # Delete can audit a retained table. A move must keep
                        # its definition intact if no outbox task can own it.
                        raise PhysicalCleanupIdentityError(
                            f"Cannot move storage for aggregate {definition.id}: "
                            "its previous table location could not be verified."
                        ) from exc
                    _remember_manual_cleanup_aggregate(
                        db, model_id=model_id, definition=definition,
                        recorded_connection_identity=exc.recorded_connection_identity,
                        current_connection_identity=exc.current_connection_identity,
                    )
                    continue
            else:
                resolved = await resolver(definition, db)
            if resolved is None:
                if artifact_kind == "pocket" and await pocket_storage_is_absent(definition, db):
                    continue
                # A purged aggregate has no outstanding physical identity.
                if (
                    artifact_kind == "aggregate"
                    and getattr(definition, "physical_table_purged_at", None)
                    is not None
                ):
                    continue
                raise PhysicalCleanupIdentityError(
                    f"{artifact_kind} {getattr(definition, 'id', '?')} has no "
                    "safe detached target identity"
                )
            task = await _task_from_resolved_identity(
                artifact_kind=artifact_kind,
                artifact_id=getattr(definition, "id"),
                model_id=model_id,
                requested_by=requested_by,
                resolved=resolved,
                db=db,
            )
            tables[task.id] = task.qualified_table_name
            db.add(task)
            _remember_task(db, task.id)
            task_ids.append(task.id)

    # Named Query artifacts (F-013-07). A never-refreshed artifact is skipped
    # (no orphan to drop). A built table whose location cannot be proved is
    # never dropped (it may be another project's or database's table); it is
    # recorded for manual cleanup in the same transaction instead.
    named_query_artifacts = list(named_query_artifacts)
    if named_query_artifacts:
        from shared.named_query.refresh import resolve_named_query_physical_table

        for artifact in named_query_artifacts:
            resolved = await resolve_named_query_physical_table(
                artifact, model_id, db
            )
            if resolved is None:
                if _named_query_has_built_generation(artifact):
                    await _record_named_query_manual_cleanup(
                        db, artifact=artifact, model_id=model_id, reason=requested_by,
                    )
                    # The person deleting or reverting is told in the same reply.
                    if isinstance(info, dict):
                        info.setdefault(_SESSION_NAMED_CLEANUP, []).append({
                            "model_id": str(model_id), "artifact_id": str(artifact.id),
                            "target_schema": getattr(artifact, "target_schema", None),
                            "physical_table_name": artifact.physical_table_name,
                        })
                continue
            task = await _task_from_resolved_identity(
                artifact_kind="named_query",
                # Superseded builds are locked by query, across artifact row replacements.
                artifact_id=artifact.named_query_id if requested_by == REFRESH_SUPERSEDED else artifact.id,
                model_id=model_id,
                requested_by=requested_by,
                resolved=resolved,
                db=db,
            )
            tables[task.id] = task.qualified_table_name
            db.add(task)
            _remember_task(db, task.id)
            task_ids.append(task.id)
    return task_ids


async def detach_aggregate_storage(db: AsyncSession, aggregate: AggregateDefinition) -> None:
    """Transfer one locked generation before editing its target or schema."""
    if aggregate.physical_table_purged_at is not None or (
        aggregate.status == "retired" and aggregate.physical_table_manual_cleanup_at is not None
    ):
        # A required retirement audit already owns the unresolved
        # disposition. Leave the original identity on the retired row.
        return
    await schedule_model_physical_cleanup(
        db,
        model_id=aggregate.model_id,
        aggregate_definitions=[aggregate],
        pocket_definitions=(),
        requested_by=TARGET_REPOINT,
    )
    forget_aggregate_storage(aggregate)


async def detach_target_storage(db: AsyncSession, target_id: UUID) -> None:
    """Transfer the current generations to the outbox before editing a target.

    The caller holds the target or connection write lock and has not edited it. Read
    and lock artifact rows in the same family order as invalidation and model
    deletion. A later build gets a different name even if storage moves back.
    """
    from shared.artifact_table_name import new_artifact_table_name
    from shared.db.models import NamedQuery
    from shared.named_query.refresh import resolve_named_query_physical_table
    from shared.pocket.refresh import forget_pocket_storage, schedule_pocket_storage_drop

    aggregates = await db.scalars(
        select(AggregateDefinition)
        .where(AggregateDefinition.target_id == target_id)
        .order_by(AggregateDefinition.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for aggregate in aggregates:
        await detach_aggregate_storage(db, aggregate)

    pockets = await db.scalars(
        select(PocketDefinition)
        .where(PocketDefinition.target_id == target_id)
        .order_by(PocketDefinition.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for pocket in pockets:
        try:
            await schedule_pocket_storage_drop(pocket, db, requested_by=TARGET_REPOINT)
        except ValueError as exc:
            raise PhysicalCleanupIdentityError(
                f"Cannot move storage for pocket {pocket.id}: its previous table location could not be verified."
            ) from exc
        forget_pocket_storage(pocket)
        pocket.source_update_previous_manifest = None
        pocket.source_update_was_servable = False

    named_queries = await db.execute(
        select(NamedQueryArtifact, NamedQuery.model_id)
        .join(NamedQuery, NamedQuery.id == NamedQueryArtifact.named_query_id)
        .where(NamedQueryArtifact.target_id == target_id)
        .order_by(NamedQueryArtifact.id)
        .with_for_update(of=NamedQueryArtifact)
        .execution_options(populate_existing=True)
    )
    for artifact, model_id in named_queries:
        location = await resolve_named_query_physical_table(artifact, model_id, db)
        if location is not None:
            await schedule_table_physical_cleanup(
                db, artifact_kind="named_query", artifact_id=artifact.named_query_id,
                model_id=model_id, resolved=location, requested_by=TARGET_REPOINT,
            )
        elif _named_query_has_built_generation(artifact):
            # The table cannot be proved to be the one at the old address, so
            # nothing drops it. The move commits with its evidence recorded.
            await _record_named_query_manual_cleanup(
                db, artifact=artifact, model_id=model_id, reason=TARGET_REPOINT,
            )
        else:
            continue
        artifact.physical_table_name = new_artifact_table_name("nq", None)
        # A second move or deletion before refresh must not report the
        # allocated name as another completed generation.
        artifact.last_refresh_at = None
        artifact.active_refresh_run_id = None
        artifact.proven_as_of_watermark = None
        artifact.row_manifest = None
        artifact.source_update_previous_manifest = None
        artifact.source_update_was_servable = False
        artifact.target_schema = None
        artifact.row_count = None


def _named_query_has_built_generation(artifact: NamedQueryArtifact) -> bool:
    """Whether a refresh completed a table under the artifact's current name."""
    from shared.named_query.refresh import recorded_named_query_build_binding

    return (
        recorded_named_query_build_binding(artifact) is not None
        or artifact.last_refresh_at is not None
        or artifact.active_refresh_run_id is not None
    )


# Routing fields an administrator needs to find a retained table. The
# credential preview owns the secret policy; this list only narrows it.
_AUDIT_ADDRESS_KEYS = (
    "host", "port", "database", "account", "project_id", "location",
    "catalog", "schema", "server_hostname", "http_path",
)
# Network locations, where a URL, user@host or key=value form can embed a
# login. Identifiers such as a database name are passed to the driver on their
# own, so "warehouse@east" is a database name there, not a credential.
_AUDIT_NETWORK_KEYS = frozenset({"host", "server_hostname", "http_path"})
_NETWORK_CREDENTIAL_MARKERS = ("://", "@", "?", "#", "=")


def _audit_address(values: object) -> tuple[dict[str, object], list[str]]:
    """Return the recordable routing fields and the names of those withheld.

    A field is withheld when it holds a value the credential preview refuses,
    or a network location in a form that can carry a login.
    """
    if not isinstance(values, dict):
        return {}, []
    preview = credential_preview(values)
    kept: dict[str, object] = {}
    withheld: list[str] = []
    for key in _AUDIT_ADDRESS_KEYS:
        value = values.get(key)
        if value is None or value == "":
            continue
        recordable = type(preview.get(key)) in (str, int) and not (
            key in _AUDIT_NETWORK_KEYS and isinstance(value, str)
            and any(marker in value for marker in _NETWORK_CREDENTIAL_MARKERS)
        )
        if recordable:
            kept[key] = value
        else:
            withheld.append(key)
    return kept, withheld


async def _previous_target_configuration(db: AsyncSession, target, model_id: object) -> dict:
    """An administrator's lead only. Never use this address to authorise DDL."""
    from shared.artifact_target_binding import _connection_inputs
    from shared.config.source_db import resolve_connection_bq_project
    from shared.connection_scope import CrossProjectConnectionError, resolve_endpoint_connection_for_model

    evidence: dict[str, object] = {"verified_build_location": False}
    if target is None or target.model_id != model_id:
        return {**evidence, "resolution_error": "target_missing_or_out_of_scope"}
    evidence["project_connection_id"] = str(target.project_connection_id)
    try:
        conn = await resolve_endpoint_connection_for_model(db, target, model_id=model_id)
    except CrossProjectConnectionError:
        return {**evidence, "resolution_error": "connection_out_of_scope"}
    except ValueError:
        return {**evidence, "resolution_error": "model_missing"}

    evidence["connection_type"] = conn.connection_type
    address: dict[str, object] = {}
    withheld: set[str] = set()
    evidence["address"] = address

    def overlay(values: object) -> None:
        # A later layer is the effective value. When it cannot be recorded,
        # an earlier raw value must not stand in for it.
        kept, refused = _audit_address(values)
        for key in refused:
            address.pop(key, None)
            withheld.add(key)
        address.update(kept)
        withheld.difference_update(kept)

    overlay(conn.config)
    try:
        connector = normalize_connection_type(conn.connection_type)
        if connector in ("postgresql", "redshift"):
            try:
                endpoint = await resolve_connection_target_db_endpoint(conn, tenant_session=db)
            except Exception:
                # Missing defaults need not erase explicit parts of the address.
                credentials, _ = _connection_inputs(conn)
                overlay(credentials)
                raise
            overlay(endpoint)
        elif connector == "bigquery":
            overlay({"project_id": resolve_connection_bq_project(conn)})
        else:
            credentials, _ = _connection_inputs(conn)
            overlay(credentials)
        if not address and not withheld:
            evidence["resolution_error"] = "no_configured_address"
    except Exception as exc:
        # Exception messages can include connection strings or credential values.
        evidence["resolution_error"] = type(exc).__name__
    if withheld:
        evidence["address_withheld_fields"] = sorted(withheld)
    return evidence


async def _record_named_query_manual_cleanup(
    db: AsyncSession, *, artifact: NamedQueryArtifact, model_id: object, reason: str,
) -> None:
    """Record an unproven Named Query table in the caller's transaction.

    The required audit row is the durable record and the administrator's
    notice; a warning follows once the transaction commits.
    """
    from shared.artifact_location import stored_target_location
    from shared.audit.logger import audit_required
    from shared.db.models import DataTarget
    from shared.named_query.refresh import recorded_named_query_build_binding

    binding = recorded_named_query_build_binding(artifact)
    recorded = None
    if binding is not None:
        recorded = binding.identity_dict()
        if binding.resolved_endpoint is not None:
            endpoint, withheld = _audit_address(binding.resolved_endpoint)
            recorded = {**recorded, "resolved_endpoint": endpoint}
            if withheld:
                recorded["resolved_endpoint_withheld_fields"] = withheld
    target = await db.get(DataTarget, artifact.target_id)
    schema, table = stored_target_location(
        artifact.target_schema, artifact.physical_table_name,
        target.config if target is not None and target.model_id == model_id else None,
    )
    record = {
        "tenant": str(db.info.get("tenant_id") or "unknown"),
        "model_id": str(model_id),
        "named_query_id": str(artifact.named_query_id),
        "target_id": str(artifact.target_id),
        "target_schema": schema or None,
        "physical_table_name": table,
        "recorded_target_binding": recorded,
        "previous_configuration": await _previous_target_configuration(db, target, model_id),
    }
    await audit_required(
        db, action="named_query.manual_cleanup_required", severity="critical",
        target_type="named_query", target_id=artifact.named_query_id,
        target_name=artifact.physical_table_name,
        detail={"reason": reason, "manual_cleanup_named_queries": [record]},
    )
    transaction = db.sync_session.get_transaction()
    records = getattr(transaction, _TRANSACTION_MANUAL_CLEANUP_NAMED_QUERIES, None)
    if records is None:
        records = []
        setattr(transaction, _TRANSACTION_MANUAL_CLEANUP_NAMED_QUERIES, records)
    records.append(record)


def forget_aggregate_storage(aggregate: AggregateDefinition) -> None:
    """Allocate the next table name after handing the old location to cleanup."""
    from shared.artifact_table_name import new_artifact_table_name

    aggregate.physical_table_name = new_artifact_table_name("agg", None)
    aggregate.built_for_storage_binding = {}
    aggregate.storage_bytes = None
    aggregate.agg_row_count = None
    aggregate.target_schema = None
    aggregate.source_update_was_servable = False


async def record_detached_aggregate_purge(
    db: AsyncSession, aggregate_id: UUID,
) -> None:
    """Record retirement from completed storage transfer and DROP evidence."""
    from shared.aggregate_table_ops import record_aggregate_purge

    with db.no_autoflush:
        aggregate = await db.get(
            AggregateDefinition, aggregate_id, with_for_update=True, populate_existing=True,
        )
    if (
        aggregate is None
        or aggregate.retired_at is None
        or aggregate.built_for_storage_binding != {}
        or aggregate.physical_table_purged_at is not None
        or aggregate.physical_table_manual_cleanup_at is not None
    ):
        return
    await db.flush()
    pending = await db.scalar(select(exists().where(
        PhysicalCleanupTask.artifact_kind == "aggregate",
        PhysicalCleanupTask.artifact_id == aggregate.id,
        PhysicalCleanupTask.status.in_(RETRYABLE_STATUSES),
    )))
    if pending:
        return
    completed = (await db.scalars(select(PhysicalCleanupTask).where(
        PhysicalCleanupTask.artifact_kind == "aggregate",
        PhysicalCleanupTask.artifact_id == aggregate.id,
        PhysicalCleanupTask.requested_by == TARGET_REPOINT,
        PhysicalCleanupTask.status == "succeeded",
        PhysicalCleanupTask.completed_at.is_not(None),
    ).order_by(PhysicalCleanupTask.requested_at.desc()).limit(1))).first()
    if completed is None:
        return
    record_aggregate_purge(
        db, aggregate, table_name=completed.qualified_table_name.rsplit(".", 1)[-1],
        reason=TARGET_REPOINT, completed_at=completed.completed_at,
    )


def _detached_connection(task: PhysicalCleanupTask) -> ArtifactTargetExecutionConnection:
    """Restore the verified internal target identity captured by the outbox."""
    return ArtifactTargetExecutionConnection(
        id=task.connection_id,
        project_id=task.project_id,
        connection_type=task.connection_type,
        display_name=task.connection_display_name,
        encrypted_credentials=task.encrypted_credentials,
        config=deepcopy(task.connection_config or {}),
    )


async def _execute_task(task: PhysicalCleanupTask, db: AsyncSession) -> bool:
    if task.artifact_kind == "pocket" and task.requested_by in (
        "pocket_max_rows_eviction", "pocket_budget_eviction",
    ):
        pocket = await db.get(PocketDefinition, task.artifact_id)
        if (
            pocket is not None
            and pocket.physical_table_name == task.qualified_table_name.rsplit(".", 1)[-1]
            and bool(pocket.built_for_storage_binding)
        ):
            # A task queued before generation-specific names were introduced
            # can still be retried after a rebuild under the same name. The
            # live pocket now owns that table, so its old DROP is obsolete.
            logger.info("Skipping superseded pocket cleanup task %s", task.id)
            return False
    if task.requested_by in (REFRESH_CANDIDATE, REFRESH_SUPERSEDED, POCKET_TTL_EVICTION, TARGET_REPOINT):
        from shared.aggregate_refresh_lock import aggregate_refresh_lock
        from shared.named_query_refresh_lock import named_query_refresh_lock
        from shared.pocket_refresh_lock import pocket_refresh_lock

        # A build registers its cleanup before writing, while holding the
        # corresponding refresh lock. A published table is now owned by its
        # metadata pointer, so the candidate task becomes a no-op.
        lock, kind, owner = {
            "aggregate": (aggregate_refresh_lock, AggregateDefinition, AggregateDefinition.id),
            "pocket": (pocket_refresh_lock, PocketDefinition, PocketDefinition.id),
            "named_query": (named_query_refresh_lock, NamedQueryArtifact, NamedQueryArtifact.named_query_id),
        }[task.artifact_kind]
        async with lock(db, task.artifact_id):
            published = await db.scalars(select(kind.physical_table_name).where(owner == task.artifact_id))
            if task.qualified_table_name.rsplit(".", 1)[-1] in published.all():
                if task.requested_by == TARGET_REPOINT:
                    # Publication can change while the detached identity stays valid.
                    raise RuntimeError(
                        "The detached table name still has a published owner; cleanup is unconfirmed."
                    )
                return False
            return await _drop_task_table(task, db)
    return await _drop_task_table(task, db)


async def _drop_task_table(task: PhysicalCleanupTask, db: AsyncSession) -> bool:
    connection = _detached_connection(task)
    if normalize_connection_type(task.connection_type) in ("postgresql", "redshift"):
        from shared.config.source_db import resolve_source_db_endpoint
        from shared.security.credential_crypto import decrypt_json

        # Older queued tasks did not capture effective defaults. Resolving them
        # now cannot establish which database owned the table at scheduling.
        credentials = decrypt_json(connection.encrypted_credentials) if connection.encrypted_credentials else {}
        try:
            await resolve_source_db_endpoint(credentials, connection.config)
        except KeyError as exc:
            raise PhysicalCleanupIdentityError(
                "Cleanup task has no complete recorded storage endpoint; "
                "reconcile its original host, port and database before re-driving."
            ) from exc
    table_ref = quote_table_ref(
        task.connection_type, task.qualified_table_name
    )
    await execute_source_ddl(
        connection,
        f"DROP TABLE IF EXISTS {table_ref}",
        tenant_session=db,
        purpose=f"physical_cleanup:{task.requested_by}",
    )
    return True


async def drain_physical_cleanup_tasks(
    db: AsyncSession,
    *,
    task_ids: Iterable[UUID] | None = None,
    batch_size: int = 100,
    raise_on_error: bool = False,
) -> int:
    """Attempt due cleanup rows once each, retaining failures for retry.

    Without ``task_ids`` only due rows are attempted: pending rows, and failed
    rows whose backoff has elapsed.  A parked row (failed, no next attempt) is
    attempted only when named in ``task_ids`` (Bug-10534).

    Each row is re-claimed with ``FOR UPDATE SKIP LOCKED`` and the claim is
    committed as a lease before the DROP runs, so no lock or write is held
    across the target wait (Bug-13236).  A process crash leaves the row due
    again once the lease expires; a
    target failure commits ``failed`` plus complete identity/error/attempt state;
    success commits terminal evidence.  A failed status update after successful
    DDL is also safe: the pending row retries an idempotent ``IF EXISTS`` drop.
    """
    explicit_ids = [UUID(str(value)) for value in task_ids or ()]
    now = datetime.now(timezone.utc)
    stmt = select(PhysicalCleanupTask.id).where(
        PhysicalCleanupTask.status.in_(RETRYABLE_STATUSES)
    )
    if explicit_ids:
        stmt = stmt.where(PhysicalCleanupTask.id.in_(explicit_ids))
    else:
        stmt = stmt.where(
            or_(
                and_(
                    PhysicalCleanupTask.status == "pending",
                    PhysicalCleanupTask.next_attempt_at.is_(None),
                ),
                PhysicalCleanupTask.next_attempt_at <= now,
            )
        )
    due_ids = list((await db.execute(
        stmt.order_by(PhysicalCleanupTask.requested_at).limit(batch_size)
    )).scalars().all())

    attempted = 0
    for task_id in due_ids:
        claim = await db.execute(
            select(PhysicalCleanupTask)
            .where(PhysicalCleanupTask.id == task_id)
            .where(PhysicalCleanupTask.status.in_(RETRYABLE_STATUSES))
            .with_for_update(skip_locked=True)
        )
        task = claim.scalar_one_or_none()
        if task is None:
            continue

        attempted += 1
        attempted_at = datetime.now(timezone.utc)
        task.attempts += 1
        task.last_attempt_at = attempted_at
        # Bug-13236: the DROP must not run while this transaction holds the
        # row lock and the attempt write. Commit the claim as a lease (not due
        # again until the DDL deadline has passed), then drop with nothing held.
        # A second attempt after the lease only repeats an idempotent drop.
        task.next_attempt_at = attempted_at + _claim_lease()
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("Bug-13236 cleanup task %s claim commit failed", task_id)
            if raise_on_error:
                raise
            continue
        try:
            dropped = await _execute_task(task, db)
        except Exception as exc:
            safe_detail = scrub_url_from_text(str(exc)) or type(exc).__name__
            error = f"{type(exc).__name__}: {safe_detail}"
            task.status = "failed"
            task.completed_at = None
            if isinstance(exc, _NON_RETRYABLE_ERRORS):
                # Still refused (fail closed), but parked: the same snapshot
                # would fail the same way on every retry (Bug-10534).
                task.next_attempt_at = None
                task.error_message = f"{PARKED_REASON_PREFIX}{error}"[:4000]
                logger.warning(
                    "Bug-8140 cleanup task %s parked after attempt %s; fix the "
                    "connection configuration and re-drive it: %s",
                    task.id, task.attempts, error,
                )
            else:
                task.next_attempt_at = attempted_at + _retry_delay(task.attempts)
                task.error_message = error[:4000]
                logger.warning(
                    "Bug-8140 cleanup task %s failed on attempt %s; next "
                    "attempt at %s: %s",
                    task.id, task.attempts, task.next_attempt_at.isoformat(),
                    task.error_message,
                )
        else:
            task.status = "succeeded"
            task.next_attempt_at = None
            task.completed_at = attempted_at
            task.error_message = None
            if dropped and task.artifact_kind == "pocket" and task.requested_by in (
                "pocket_max_rows_eviction", "pocket_budget_eviction",
            ):
                pocket = await db.get(PocketDefinition, task.artifact_id, with_for_update=True)
                if pocket is not None and pocket.status == "failed":
                    pocket.target_schema = None
                    pocket.storage_bytes = None
                    pocket.row_count = None
                    pocket.built_for_storage_binding = {}
            logger.info(
                "Bug-8140 cleanup task %s succeeded for %s %s",
                task.id, task.artifact_kind, task.artifact_id,
            )

        try:
            if (
                task.status == "succeeded"
                and task.artifact_kind == "aggregate"
                and task.requested_by in (TARGET_REPOINT, REFRESH_CANDIDATE, REFRESH_SUPERSEDED)
            ):
                # Take the aggregate lock before the outcome flush so
                # concurrent task completions observe committed outcomes.
                await record_detached_aggregate_purge(db, task.artifact_id)
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception(
                "Bug-8140 cleanup task %s outcome commit failed; idempotent "
                "retry remains authoritative",
                task_id,
            )
            if raise_on_error:
                raise

    return attempted


async def attempt_scheduled_physical_cleanup(db: AsyncSession) -> int:
    """Best-effort immediate drain after the caller's metadata commit.

    The durable rows, not this request-local attempt, own correctness.  A tenant
    DB outage while claiming them is logged and left for the scheduler; it must
    not turn an already-committed model/project delete into a false HTTP failure.
    """
    task_ids = pop_scheduled_cleanup_task_ids(db)
    if not task_ids:
        return 0
    try:
        return await drain_physical_cleanup_tasks(db, task_ids=task_ids)
    except Exception:
        await db.rollback()
        logger.exception(
            "Bug-8140 immediate cleanup drain failed after metadata commit; "
            "%d durable task(s) remain retryable",
            len(task_ids),
        )
        return 0
