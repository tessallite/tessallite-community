"""Runtime-database receipt storage.

The model database owns definitions and telemetry.  This module owns the
answer receipt and the migration owner’s local audit history.  It deliberately keeps
the runtime engine lazy: importing shared models must not open a connection,
and services which do not serve analytical answers must not acquire runtime
database credentials.

The receipt row contains no result rows, SQL secrets, or source credentials.
The query-router supplies a validated, redacted payload describing the bound
request and the observations that produced the answer.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Mapping

from sqlalchemy import JSON, DateTime, Index, String, Text, select

from shared.db.pooling import internal_pool_kwargs, internal_server_settings
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    InterfaceError,
    SQLAlchemyError,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from shared.config.settings import get_settings

logger = logging.getLogger(__name__)


class RuntimeDatabaseUnavailable(RuntimeError):
    """The configured runtime receipt database cannot be reached."""


class RuntimeReceiptCommitUnknown(RuntimeError):
    """A receipt commit acknowledgement was lost and could not be resolved."""


class RuntimeReceiptConflict(RuntimeError):
    """A receipt identity was reused for different canonical content."""


class RuntimeBase(DeclarativeBase):
    """Base metadata for the separate ``tessallite_runtime`` database."""


class MigrationAuditEvent(RuntimeBase):
    """Runtime schema changes recorded by the migration role alone."""

    __tablename__ = "migration_audit_events"
    __table_args__ = {"schema": "receipts"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor_email: Mapped[str] = mapped_column(Text)
    target_name: Mapped[str] = mapped_column(Text)
    detail: Mapped[dict] = mapped_column(JSONB)


class ExecutionReceipt(RuntimeBase):
    """One immutable, scope-authorized record of a successful answer."""

    __tablename__ = "execution_receipts"

    receipt_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    model_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    user_identity: Mapped[str] = mapped_column(String(255), nullable=False)
    persona_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    protocol: Mapped[str] = mapped_column(String(32), nullable=False)
    client_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    canonical_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    __table_args__ = (
        Index("ix_execution_receipts_created_at", "created_at"),
        Index(
            "ix_execution_receipts_scope",
            "tenant_id",
            "project_id",
            "model_id",
            "created_at",
        ),
        {"schema": "receipts"},
    )


_REQUIRED_PAYLOAD_SECTIONS = frozenset(
    {"schema_version", "scope", "binding", "security", "request", "route", "observation"}
)
_FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "raw_query",
        "sql",
        "routed_sql",
        "source_sql",
        "rows",
        "result_rows",
        "secrets",
        "secret",
        "password",
        "credential",
        "credentials",
        "authorization",
        "access_token",
        "refresh_token",
    }
)


@dataclass(frozen=True, slots=True)
class ExecutionReceiptDraft:
    """Validated, immutable input for one runtime receipt.

    The scope columns and the payload are one contract.  ``validate`` refuses
    a payload whose embedded scope/security identity disagrees with the typed
    columns, preventing a caller from supplying an unrelated tenant or model
    alongside otherwise plausible evidence.
    """

    tenant_id: str
    project_id: uuid.UUID
    model_id: uuid.UUID
    user_identity: str
    protocol: str
    client_kind: str | None
    payload: Mapping[str, Any]
    persona_id: uuid.UUID | None = None
    receipt_id: uuid.UUID | None = None

    def validate(self) -> dict[str, Any]:
        if not str(self.tenant_id).strip():
            raise ValueError("receipt tenant_id is required")
        if not str(self.user_identity).strip():
            raise ValueError("receipt user_identity is required")
        if not str(self.protocol).strip():
            raise ValueError("receipt protocol is required")
        if not isinstance(self.payload, Mapping) or not self.payload:
            raise ValueError("receipt payload must be a non-empty mapping")
        payload = dict(self.payload)
        missing = _REQUIRED_PAYLOAD_SECTIONS.difference(payload)
        if missing:
            raise ValueError(
                "receipt payload is missing required sections: "
                + ", ".join(sorted(missing))
            )
        if payload.get("schema_version") != 1:
            raise ValueError("unsupported execution receipt schema version")

        scope = payload.get("scope")
        if not isinstance(scope, Mapping):
            raise ValueError("receipt payload scope must be an object")
        expected_scope = {
            "tenant_id": str(self.tenant_id),
            "project_id": str(self.project_id),
            "model_id": str(self.model_id),
        }
        if {
            key: str(scope.get(key, "")) for key in expected_scope
        } != expected_scope:
            raise ValueError("receipt payload scope does not match receipt identity")

        security = payload.get("security")
        if not isinstance(security, Mapping):
            raise ValueError("receipt payload security must be an object")
        expected_persona = str(self.persona_id) if self.persona_id is not None else None
        if security.get("persona_id") != expected_persona:
            raise ValueError("receipt persona identity does not match receipt identity")
        retained_scope = security.get("retained_result_scope")
        if retained_scope is not None and (
            not isinstance(retained_scope, str) or len(retained_scope) != 64
            or any(char not in "0123456789abcdef" for char in retained_scope)
        ):
            raise ValueError("receipt retained-result scope must be a SHA256 fingerprint or null")

        request = payload.get("request")
        if not isinstance(request, Mapping) or request.get("protocol") != str(self.protocol):
            raise ValueError("receipt request protocol does not match receipt identity")

        _reject_forbidden_keys(payload)
        try:
            encoded = json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("receipt payload must contain JSON-safe values") from exc
        return json.loads(encoded)

    def canonical_identity(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Return all immutable row identity plus payload fields."""
        return {
            "tenant_id": str(self.tenant_id),
            "project_id": str(self.project_id),
            "model_id": str(self.model_id),
            "user_identity": str(self.user_identity),
            "protocol": str(self.protocol),
            "client_kind": str(self.client_kind) if self.client_kind else None,
            "persona_id": str(self.persona_id) if self.persona_id is not None else None,
            "payload": payload,
        }


_runtime_engine = None
_runtime_factory: async_sessionmaker[AsyncSession] | None = None
_runtime_factory_lock = threading.Lock()


def _runtime_database_url() -> str:
    url = str(get_settings().RUNTIME_DATABASE_URL or "").strip()
    if not url:
        raise RuntimeDatabaseUnavailable(
            "The runtime receipt database is not configured; "
            "set RUNTIME_DATABASE_URL before serving analytical answers."
        )
    return url


def runtime_pool_size(settings: Any) -> int:
    """Connections the runtime engine keeps, with no overflow.

    Bug-10490: working-table builds, answer receipts and the readiness probe
    share this pool. Every admitted build may hold a connection, so the pool
    always keeps two more than the build admission limit; otherwise concurrent
    builds starve receipt writes and readiness.
    """
    return max(
        int(settings.RUNTIME_DB_POOL_SIZE),
        int(settings.RUNTIME_WORKAREA_MAX_CONCURRENT_BUILDS) + 2,
    )


async def get_runtime_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the lazily-created application-role runtime session factory."""
    global _runtime_engine, _runtime_factory
    if _runtime_factory is None:
        # Engine construction is synchronous.  A process-local lock keeps two
        # simultaneous first requests from opening duplicate pools without
        # introducing a second connection-management framework.
        with _runtime_factory_lock:
            if _runtime_factory is None:
                url = _runtime_database_url()
                settings = get_settings()
                _runtime_engine = create_async_engine(
                    url,
                    **internal_pool_kwargs(runtime_pool_size(settings), settings),
                    pool_pre_ping=True,
                    pool_recycle=1800,
                    echo=False,
                    connect_args={"server_settings": internal_server_settings(settings)},
                )
                _runtime_factory = async_sessionmaker(
                    _runtime_engine,
                    expire_on_commit=False,
                    info={"database": "runtime"},
                )
    return _runtime_factory


@asynccontextmanager
async def get_runtime_db() -> AsyncIterator[AsyncSession]:
    """Yield one application-role runtime session."""
    factory = await get_runtime_session_factory()
    async with factory() as session:
        yield session


async def close_runtime_database() -> None:
    """Dispose the process-local runtime engine during service shutdown."""
    global _runtime_engine, _runtime_factory
    engine = _runtime_engine
    _runtime_engine = None
    _runtime_factory = None
    if engine is not None:
        await engine.dispose()


def canonical_json(value: Mapping[str, Any]) -> str:
    """Return the stable JSON representation used for receipt identity."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def receipt_content_hash(payload: Mapping[str, Any]) -> str:
    """Hash canonical receipt content without storing a second copy."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _reject_forbidden_keys(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            normalized = str(key).casefold()
            if normalized in _FORBIDDEN_PAYLOAD_KEYS:
                raise ValueError(f"receipt payload contains forbidden field {key!r}")
            _reject_forbidden_keys(nested)
    elif isinstance(value, (list, tuple)):
        for nested in value:
            _reject_forbidden_keys(nested)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("receipt payload cannot contain non-finite numbers")


async def _read_by_id(
    factory: async_sessionmaker[AsyncSession],
    receipt_id: uuid.UUID,
    *,
    tenant_id: str,
    project_id: uuid.UUID,
    model_id: uuid.UUID,
) -> ExecutionReceipt | None:
    async with factory() as session:
        result = await session.execute(
            select(ExecutionReceipt).where(
                ExecutionReceipt.receipt_id == receipt_id,
                ExecutionReceipt.tenant_id == str(tenant_id),
                ExecutionReceipt.project_id == project_id,
                ExecutionReceipt.model_id == model_id,
            )
        )
        return result.scalar_one_or_none()


def _validated_existing_hash(row: ExecutionReceipt) -> str:
    """Rebuild a stored row's canonical identity before idempotent reuse."""
    stored_draft = ExecutionReceiptDraft(
        tenant_id=row.tenant_id,
        project_id=row.project_id,
        model_id=row.model_id,
        user_identity=row.user_identity,
        protocol=row.protocol,
        client_kind=row.client_kind,
        persona_id=row.persona_id,
        payload=row.payload,
        receipt_id=row.receipt_id,
    )
    stored_payload = stored_draft.validate()
    calculated_hash = receipt_content_hash(
        stored_draft.canonical_identity(stored_payload)
    )
    if row.canonical_hash != calculated_hash:
        raise RuntimeReceiptConflict(
            f"Receipt {row.receipt_id} contains invalid canonical content."
        )
    return calculated_hash


async def stage_execution_receipt(
    *,
    session: AsyncSession,
    draft: ExecutionReceiptDraft,
) -> ExecutionReceipt:
    """Stage one validated receipt in an existing runtime transaction.

    This is the transaction-scoped counterpart to ``write_execution_receipt``.
    It performs the same draft validation, canonical hash calculation, and
    immutable-ID conflict check, but deliberately does not commit. A caller can
    therefore stage the receipt beside a workarea publication update and let
    one short transaction make both durable together.
    """
    if not isinstance(draft, ExecutionReceiptDraft):
        raise TypeError("stage_execution_receipt requires an ExecutionReceiptDraft")
    receipt_id = draft.receipt_id or uuid.uuid4()
    effective_draft = (
        draft if draft.receipt_id is not None else replace(draft, receipt_id=receipt_id)
    )
    content = effective_draft.validate()
    canonical_identity = effective_draft.canonical_identity(content)
    content_hash = receipt_content_hash(canonical_identity)
    result = await session.execute(
        select(ExecutionReceipt).where(ExecutionReceipt.receipt_id == receipt_id)
    )
    existing = result.scalar_one_or_none()
    if existing is not None:
        raise RuntimeReceiptConflict(
            f"Receipt {receipt_id} already exists; duplicate staging is not allowed."
        )
    row = ExecutionReceipt(
        receipt_id=receipt_id,
        tenant_id=str(effective_draft.tenant_id),
        project_id=effective_draft.project_id,
        model_id=effective_draft.model_id,
        user_identity=str(effective_draft.user_identity),
        persona_id=effective_draft.persona_id,
        protocol=str(effective_draft.protocol),
        client_kind=(
            str(effective_draft.client_kind)
            if effective_draft.client_kind
            else None
        ),
        canonical_hash=content_hash,
        payload=content,
        created_at=datetime.now(timezone.utc),
    )
    try:
        session.add(row)
        await session.flush()
    except IntegrityError as exc:
        raise RuntimeReceiptConflict(
            f"Receipt {receipt_id} could not be staged because its identity "
            "already conflicts with stored receipt content."
        ) from exc
    return row


def _commit_acknowledgement_is_uncertain(exc: DBAPIError) -> bool:
    """Identify transport failures where PostgreSQL may already have committed."""
    if exc.connection_invalidated:
        return True
    # InterfaceError is the driver-level connection/protocol failure class.
    # An OperationalError without an invalidated connection is a deterministic
    # statement/transaction failure (for example a lock or serialization
    # refusal), so it must not be treated as a successful same-ID replay.
    return isinstance(exc, InterfaceError)


async def write_execution_receipt(
    *,
    draft: ExecutionReceiptDraft,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> ExecutionReceipt:
    """Insert one receipt and resolve an uncertain commit by the same ID.

    A caller may supply a session factory in behavior tests.  Production uses
    the configured runtime application role.  A failed commit is never treated
    as success: the new session readback is accepted only when the same ID and
    canonical hash are present.
    """
    if not isinstance(draft, ExecutionReceiptDraft):
        raise TypeError("write_execution_receipt requires an ExecutionReceiptDraft")
    content = draft.validate()
    receipt_id = draft.receipt_id or uuid.uuid4()
    canonical_identity = draft.canonical_identity(content)
    content_hash = receipt_content_hash(canonical_identity)
    factory = session_factory or await get_runtime_session_factory()
    row = ExecutionReceipt(
        receipt_id=receipt_id,
        tenant_id=str(draft.tenant_id),
        project_id=draft.project_id,
        model_id=draft.model_id,
        user_identity=str(draft.user_identity),
        persona_id=draft.persona_id,
        protocol=str(draft.protocol),
        client_kind=str(draft.client_kind) if draft.client_kind else None,
        canonical_hash=content_hash,
        payload=content,
        created_at=datetime.now(timezone.utc),
    )
    try:
        async with factory() as session:
            session.add(row)
            await session.commit()
        return row
    except IntegrityError as exc:
        # A duplicate primary key or another integrity violation is a
        # deterministic conflict.  It must not be reclassified as an
        # acknowledgement uncertainty and must never silently accept a
        # hash-only match.
        raise RuntimeReceiptConflict(
            f"Receipt {receipt_id} could not be inserted because its identity "
            "already conflicts with stored receipt content."
        ) from exc
    except DBAPIError as exc:
        # A transport/database failure during commit may have happened after
        # PostgreSQL accepted the row.  Only this genuinely uncertain class
        # gets a fresh, scoped same-ID readback.
        if not _commit_acknowledgement_is_uncertain(exc):
            raise RuntimeDatabaseUnavailable(
                "The runtime receipt database rejected the receipt write."
            ) from exc
        try:
            existing = await _read_by_id(
                factory,
                receipt_id,
                tenant_id=str(draft.tenant_id),
                project_id=draft.project_id,
                model_id=draft.model_id,
            )
        except Exception as read_exc:
            raise RuntimeReceiptCommitUnknown(
                "Receipt commit acknowledgement was uncertain and the "
                "same receipt could not be read back."
            ) from read_exc
        if existing is not None:
            existing_hash = _validated_existing_hash(existing)
            if existing_hash == content_hash:
                return existing
            raise RuntimeReceiptConflict(
                f"Receipt {receipt_id} already contains different canonical content."
            ) from exc
        raise RuntimeReceiptCommitUnknown(
            "Receipt commit failed; the answer cannot be acknowledged as successful."
        ) from exc
    except SQLAlchemyError as exc:
        # Programming/configuration errors are not an acknowledgement
        # uncertainty.  Preserve the failure for the API's fail-closed map.
        raise RuntimeDatabaseUnavailable(
            "The runtime receipt database rejected the receipt write."
        ) from exc


async def read_execution_receipt(
    receipt_id: uuid.UUID,
    *,
    tenant_id: str,
    project_id: uuid.UUID | None = None,
    model_id: uuid.UUID | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> ExecutionReceipt | None:
    """Read a receipt only within the caller's tenant/project/model scope."""
    try:
        factory = session_factory or await get_runtime_session_factory()
        async with factory() as session:
            predicates = [
                ExecutionReceipt.receipt_id == receipt_id,
                ExecutionReceipt.tenant_id == str(tenant_id),
            ]
            if project_id is not None:
                predicates.append(ExecutionReceipt.project_id == project_id)
            if model_id is not None:
                predicates.append(ExecutionReceipt.model_id == model_id)
            result = await session.execute(
                select(ExecutionReceipt).where(*predicates)
            )
            return result.scalar_one_or_none()
    except SQLAlchemyError as exc:
        # A configured runtime engine can become unavailable after startup
        # (for example, while its PostgreSQL connection is refused or reset).
        # Keep the storage boundary typed so the existing route maps this to
        # the bounded 503 contract. ``CancelledError`` and non-SQLAlchemy
        # programming errors are intentionally not swallowed here.
        raise RuntimeDatabaseUnavailable(
            "The runtime receipt database could not be read."
        ) from exc


async def read_execution_receipts(
    receipt_ids: list[uuid.UUID],
    *,
    tenant_id: str,
    project_id: uuid.UUID,
    model_id: uuid.UUID,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> dict[uuid.UUID, ExecutionReceipt]:
    """Read one listing batch with the same tenant/model predicates as a single read."""
    if not receipt_ids:
        return {}
    try:
        factory = session_factory or await get_runtime_session_factory()
        async with factory() as session:
            result = await session.execute(
                select(ExecutionReceipt).where(
                    ExecutionReceipt.receipt_id.in_(receipt_ids),
                    ExecutionReceipt.tenant_id == str(tenant_id),
                    ExecutionReceipt.project_id == project_id,
                    ExecutionReceipt.model_id == model_id,
                )
            )
            return {row.receipt_id: row for row in result.scalars()}
    except SQLAlchemyError as exc:
        raise RuntimeDatabaseUnavailable(
            "The runtime receipt database could not be read."
        ) from exc


__all__ = [
    "ExecutionReceipt",
    "ExecutionReceiptDraft",
    "RuntimeBase",
    "RuntimeDatabaseUnavailable",
    "RuntimeReceiptCommitUnknown",
    "RuntimeReceiptConflict",
    "canonical_json",
    "close_runtime_database",
    "get_runtime_db",
    "get_runtime_session_factory",
    "read_execution_receipts",
    "read_execution_receipt",
    "receipt_content_hash",
    "stage_execution_receipt",
    "write_execution_receipt",
]
