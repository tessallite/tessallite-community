"""Contracts and ORM metadata for the runtime workarea boundary."""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import math
from decimal import Decimal
from enum import Enum
from typing import Any, Sequence

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from shared.config.settings import get_settings
from shared.connector_qualify import is_text_type, quote_table_ref
from shared.db.runtime import RuntimeBase
from shared.dry_run_write_fence import dry_run_request_id, refuse_under_dry_run
from shared.postgres_collation import PostgresCollation
from shared.process_presence import current_owner

WORKAREA_SCHEMA = "workarea"
CAPACITY_ID = 1
_RELATION_PATTERN = re.compile(r"^operand_[0-9a-f]{32}$")


class WorkareaError(RuntimeError):
    """Base class for typed runtime workarea failures."""


class WorkareaCapacityExceeded(WorkareaError):
    """The configured runtime workarea cannot admit another build."""


class WorkareaBusy(WorkareaCapacityExceeded):
    """Other requests hold the space or the build places right now."""


class WorkareaLimitExceeded(WorkareaError):
    """A relation exceeded its configured row or byte limit."""


class WorkareaStateError(WorkareaError):
    """A generation transition was invalid or its metadata was corrupt."""


class WorkareaCleanupError(WorkareaError):
    """A failed build could not release all runtime metadata/relation state."""


class WorkareaGenerationState(str, Enum):
    BUILDING = "BUILDING"
    PUBLISHED = "PUBLISHED"
    EVICTING = "EVICTING"
    RETIRED = "RETIRED"


class WorkareaCapacity(RuntimeBase):
    """One locked row containing process-independent admission reservations."""

    __tablename__ = "capacity"

    capacity_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reserved_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reserved_entries: Mapped[int] = mapped_column(Integer, nullable=False)
    active_builds: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("capacity_id = 1", name="ck_workarea_capacity_singleton"),
        CheckConstraint("reserved_bytes >= 0", name="ck_workarea_capacity_bytes"),
        CheckConstraint("reserved_entries >= 0", name="ck_workarea_capacity_entries"),
        CheckConstraint("active_builds >= 0", name="ck_workarea_capacity_builds"),
        {"schema": WORKAREA_SCHEMA},
    )


class WorkareaGeneration(RuntimeBase):
    """Durable generation identity and lifecycle metadata for one relation."""

    __tablename__ = "generations"

    generation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    model_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    origin_step_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    relation_name: Mapped[str] = mapped_column(String(63), nullable=False)
    relation_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    reserved_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    row_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Rows this generation reserved against its request's row cap (its share
    # of the request budget). ``row_count`` stays the measured, finished marker.
    reserved_rows: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    byte_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # The one public unavailable-comparison explanation belongs to the result,
    # not its optional receipt. No child diagnostic text is retained here.
    comparison_unavailable: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    receipt_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("receipts.execution_receipts.receipt_id"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    database_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    orphan_purge_after: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    admit_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    purge_after: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Lane 5: when the working table was last published or reused; pressure
    # eviction removes the least recently used first.
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cleanup_claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cleanup_retry_after: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The process building the relation, or holding its cleanup claim
    # (shared/process_presence.py). Restart recovery retires a build or claim
    # only once that process ended.
    owner_process_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, default=current_owner
    )
    # P4.2 reuse: governed query identity + expected physical column set.
    semantic_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    schema_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint("relation_name", name="uq_workarea_generation_relation"),
        UniqueConstraint(
            "request_id",
            "origin_step_id",
            name="uq_workarea_generation_origin",
        ),
        CheckConstraint(
            "relation_kind IN ('operand', 'composite_answer')",
            name="ck_workarea_generation_relation_kind",
        ),
        Index(
            "ix_workarea_generation_cleanup",
            "state",
            "orphan_purge_after",
            "purge_after",
            "cleanup_retry_after",
        ),
        Index("ix_workarea_generation_origin", "request_id", "origin_step_id"),
        Index(
            "ix_workarea_generation_reuse_lookup",
            "tenant_id",
            "project_id",
            "model_id",
            "semantic_fingerprint",
            "state",
            "admit_until",
        ),
        {"schema": WORKAREA_SCHEMA},
    )


def assert_preview_workarea_cleanup(generation: WorkareaGeneration | None) -> None:
    """Check the locked lifecycle record before touching preview-owned work."""
    preview_request_id = dry_run_request_id()
    if preview_request_id is None:
        return
    if (
        generation is None
        or generation.request_id != preview_request_id
        or generation.owner_process_id != current_owner()
        or generation.state not in (
            WorkareaGenerationState.BUILDING.value,
            WorkareaGenerationState.EVICTING.value,
        )
        # Publication clears this build deadline, including for receipt-less rows.
        or generation.orphan_purge_after is None
    ):
        refuse_under_dry_run("clean up a runtime working table outside this preview's builds")


@dataclass(frozen=True, slots=True)
class WorkareaLimits:
    """Finite capacity and safety settings captured for one admission decision."""

    operand_max_rows: int
    operand_max_bytes: int
    insert_batch_rows: int
    max_bytes: int
    request_max_rows: int
    request_max_bytes: int
    max_live_entries: int
    max_concurrent_builds: int
    orphan_safety_seconds: int
    admit_seconds: int
    completion_margin_seconds: int
    cleanup_interval_seconds: int
    cleanup_batch_size: int
    # Bug-10575: when the workarea passes the high-water share of its byte or
    # entry limit, the cleanup sweep evicts least recently used published
    # tables until it is under the low-water share.
    pressure_high_water: float = 0.8
    pressure_low_water: float = 0.6

    def __post_init__(self) -> None:
        values = (
            self.operand_max_rows,
            self.operand_max_bytes,
            self.insert_batch_rows,
            self.max_bytes,
            self.request_max_rows,
            self.request_max_bytes,
            self.max_live_entries,
            self.max_concurrent_builds,
            self.orphan_safety_seconds,
            self.admit_seconds,
            self.completion_margin_seconds,
            self.cleanup_interval_seconds,
            self.cleanup_batch_size,
        )
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value <= 0
            for value in values
        ):
            raise ValueError("Runtime workarea settings must be finite positive integers")
        if self.operand_max_rows > self.request_max_rows:
            raise ValueError(
                "operand workarea row limit cannot exceed per-request workarea rows"
            )
        if self.operand_max_bytes > self.request_max_bytes:
            raise ValueError(
                "operand workarea byte limit cannot exceed per-request workarea bytes"
            )
        if self.request_max_bytes > self.max_bytes:
            raise ValueError(
                "per-request workarea byte limit cannot exceed total workarea bytes"
            )
        if self.operand_max_bytes > self.max_bytes:
            raise ValueError("operand workarea byte limit cannot exceed total workarea bytes")
        if self.orphan_safety_seconds < (
            self.completion_margin_seconds + self.cleanup_interval_seconds
        ):
            raise ValueError(
                "orphan safety must cover the completion and cleanup interval margins"
            )
        if not 0 < self.pressure_low_water < self.pressure_high_water <= 1:
            raise ValueError(
                "workarea pressure marks must satisfy 0 < low water < high water <= 1"
            )

    @property
    def cleanup_grace(self) -> timedelta:
        return timedelta(seconds=self.completion_margin_seconds + self.cleanup_interval_seconds)


@dataclass(frozen=True, slots=True)
class WorkareaColumn:
    """One allow-listed PostgreSQL column definition for a workarea relation."""

    name: str
    sql_type: str
    nullable: bool = True
    collation: PostgresCollation | None = None


@dataclass(frozen=True, slots=True)
class WorkareaUsage:
    row_count: int
    byte_count: int


@dataclass(frozen=True, slots=True)
class WorkareaCleanupSummary:
    """Bounded evidence from one runtime workarea cleanup sweep."""

    claimed: int = 0
    retired: int = 0
    failed: int = 0
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WorkareaReservation:
    generation_id: uuid.UUID
    relation_name: str
    tenant_id: str
    project_id: uuid.UUID
    model_id: uuid.UUID
    request_id: uuid.UUID
    origin_step_id: uuid.UUID
    reserved_bytes: int
    row_limit: int
    byte_limit: int
    insert_batch_rows: int
    # P4.2: True when this reservation points at an already-published reusable
    # generation. Failure cleanup must not drop the shared relation.
    reused: bool = False
    # Bug-10314: the runtime database start time when the data was built. The
    # combining connection and publication re-check it; a restart empties
    # UNLOGGED relations, so a mismatch never serves or publishes the table.
    database_started_at: datetime | None = None


def published_reuse_enabled() -> bool:
    return get_settings().RUNTIME_WORKAREA_PUBLISHED_REUSE_ENABLED


def workarea_limits(settings: Any | None = None) -> WorkareaLimits:
    """Read finite runtime workarea capacity/safety settings."""
    source = settings or get_settings()
    values = WorkareaLimits(
        operand_max_rows=int(source.RUNTIME_WORKAREA_OPERAND_MAX_ROWS),
        operand_max_bytes=int(source.RUNTIME_WORKAREA_OPERAND_MAX_BYTES),
        insert_batch_rows=int(source.RUNTIME_WORKAREA_INSERT_BATCH_ROWS),
        max_bytes=int(source.RUNTIME_WORKAREA_MAX_BYTES),
        request_max_rows=int(source.RUNTIME_WORKAREA_REQUEST_MAX_ROWS),
        request_max_bytes=int(source.RUNTIME_WORKAREA_REQUEST_MAX_BYTES),
        max_live_entries=int(source.RUNTIME_WORKAREA_MAX_LIVE_ENTRIES),
        max_concurrent_builds=int(source.RUNTIME_WORKAREA_MAX_CONCURRENT_BUILDS),
        orphan_safety_seconds=int(source.RUNTIME_WORKAREA_ORPHAN_SAFETY_SECONDS),
        admit_seconds=int(source.RUNTIME_WORKAREA_ADMIT_SECONDS),
        completion_margin_seconds=int(
            source.RUNTIME_WORKAREA_ADMITTED_REQUEST_COMPLETION_MARGIN_SECONDS
        ),
        cleanup_interval_seconds=int(source.RUNTIME_WORKAREA_CLEANUP_INTERVAL_SECONDS),
        cleanup_batch_size=int(source.RUNTIME_WORKAREA_CLEANUP_BATCH_SIZE),
        pressure_high_water=float(source.RUNTIME_WORKAREA_PRESSURE_HIGH_WATER),
        pressure_low_water=float(source.RUNTIME_WORKAREA_PRESSURE_LOW_WATER),
    )
    return values


def request_operand_share(limits: WorkareaLimits, operand_count: int) -> tuple[int, int]:
    """Bytes and rows one operand may reserve when a request stages ``operand_count``.

    Each reservation is admitted against the request's cumulative cap, so
    reserving the full operand cap per operand admitted only
    ``request_max // operand_max`` operands (two with the defaults) however
    small the results. Splitting the request budget keeps the same request cap
    while admitting every operand of a wider composition.
    """
    count = max(int(operand_count), 1)
    return (
        max(1, min(limits.operand_max_bytes, limits.request_max_bytes // count)),
        max(1, min(limits.operand_max_rows, limits.request_max_rows // count)),
    )


def uuid_value(value: Any, field_name: str) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"{field_name} must be a UUID") from exc


def relation_name(value: str) -> str:
    if not isinstance(value, str) or not _RELATION_PATTERN.fullmatch(value):
        raise ValueError("workarea relation name is not an internally generated identifier")
    return value


def quoted_relation(value: str) -> str:
    return quote_table_ref("postgresql", f"{WORKAREA_SCHEMA}.{relation_name(value)}")


_TYPE_ALIASES = {
    "numeric": "NUMERIC",
    "decimal": "NUMERIC",
    "integer": "INTEGER",
    "int": "INTEGER",
    "bigint": "BIGINT",
    "smallint": "SMALLINT",
    "boolean": "BOOLEAN",
    "bool": "BOOLEAN",
    "text": "TEXT",
    "key": "TEXT",
    "uuid": "UUID",
    "date": "DATE",
    "timestamp": "TIMESTAMP",
    "timestamp without time zone": "TIMESTAMP",
    "timestamptz": "TIMESTAMPTZ",
    "timestamp with time zone": "TIMESTAMPTZ",
    "jsonb": "JSONB",
}

# Connector / dialect spellings that map onto the exact workarea types above
# without float or free-text coercion (P3-C8). Precision/length suffixes are
# stripped before lookup (``NUMERIC(20,0)``, ``VARCHAR(64)``, ``INT64``).
_CONNECTOR_TYPE_ALIASES = {
    "int64": "bigint",
    "int8": "bigint",
    "int32": "integer",
    "int4": "integer",
    "int16": "smallint",
    "int2": "smallint",
    "uint64": "bigint",
    "uint32": "integer",
    "uint16": "smallint",
    "number": "numeric",
    "numeric": "numeric",
    "decimal": "decimal",
    "bool": "bool",
    "boolean": "boolean",
    "uuid": "uuid",
    "uniqueidentifier": "uuid",
}

# Floating-point families (owner decision 2026-10-14, Bug-11343): a source
# that answers in floating point (BigQuery FLOAT64, Snowflake FLOAT, Spark
# DOUBLE, SQL Server float) is stored as NUMERIC, and each value as the exact
# decimal number of the float the source returned (``exact_value``). Nothing
# is rounded and no arithmetic runs in floating point inside the workarea.
_FLOAT_TYPES = frozenset({
    "float",
    "float4",
    "float8",
    "float32",
    "float64",
    "double",
    "double precision",
    "real",
    "binary_float",
    "binary_double",
})


# Precision / length only — do not truncate trailing semantic suffixes such as
# ``WITH TIME ZONE`` (Phase 3 review M6: ``timestamp(6) with time zone``).
_PRECISION_COMPONENT = re.compile(r"\([^)]*\)")


def _normalize_workarea_type_token(sql_type: str) -> str:
    """Strip whitespace and precision/length components; keep semantic suffixes.

    ``NUMERIC(20, 0)`` / ``varchar(64)`` / ``INT64`` reduce to a token family
    before alias lookup. Multi-word timestamp forms keep ``with time zone`` /
    ``without time zone`` even when a precision appears mid-token
    (``timestamp(6) with time zone`` → ``timestamp with time zone``).
    """
    cleaned = " ".join(str(sql_type).strip().casefold().split())
    if not cleaned:
        return ""
    without_precision = _PRECISION_COMPONENT.sub("", cleaned)
    return " ".join(without_precision.split())


def type_kind(sql_type: str) -> tuple[str, str]:
    """Return ``(normalized_token, PostgreSQL_workarea_canonical)``.

    Accepts exact workarea spellings and supported connector key/measure
    spellings (P3-C8). A floating-point family is stored as NUMERIC; an
    unknown token is refused so composition never widens through free text.
    """
    normalized = _normalize_workarea_type_token(sql_type)
    if normalized in _FLOAT_TYPES:
        return "numeric", "NUMERIC"
    if is_text_type(normalized) and (" " not in normalized or normalized == "character varying"):
        return "text", "TEXT"
    mapped = _CONNECTOR_TYPE_ALIASES.get(normalized, normalized)
    canonical = _TYPE_ALIASES.get(mapped)
    if canonical is None:
        raise ValueError(
            f"workarea column type {sql_type!r} is not an allowed exact type"
        )
    return mapped, canonical


def columns(value: Sequence[WorkareaColumn]) -> tuple[WorkareaColumn, ...]:
    if not value:
        raise ValueError("workarea relation requires at least one column")
    names: set[str] = set()
    normalized: list[WorkareaColumn] = []
    for column in value:
        if not isinstance(column, WorkareaColumn) or not column.name or "\x00" in column.name:
            raise ValueError("workarea column names must be non-empty safe identifiers")
        if column.name in names:
            raise ValueError(f"duplicate workarea column {column.name!r}")
        names.add(column.name)
        _kind, canonical = type_kind(column.sql_type)
        if column.collation is not None:
            proof = column.collation
            if (
                canonical != "TEXT" or not isinstance(proof, PostgresCollation)
                or len(proof.name) != 2 or not proof.definition
                or any(not isinstance(part, str) or not part or "\x00" in part for part in proof.name)
            ):
                raise ValueError("a workarea collation requires a certified text column")
        normalized.append(column)
    return tuple(normalized)


def exact_value(value: Any) -> Any:
    """A value as the workarea stores it: a float becomes the exact decimal
    number of that float (``Decimal(repr(x))``, the shortest decimal that
    reads back as the same float); any other value is returned unchanged.
    A float that is not finite has no number and is refused."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("workarea values must be finite numbers")
        return Decimal(repr(value))
    return value


def normalize_value(value: Any, column: WorkareaColumn) -> Any:
    """The value converted by ``exact_value``, validated for ``column``.
    Every writer of workarea rows stores what this returns."""
    value = exact_value(value)
    validate_value(value, column)
    return value


def validate_value(value: Any, column: WorkareaColumn) -> None:
    if value is None:
        return
    kind, _canonical = type_kind(column.sql_type)
    if isinstance(value, float):
        raise TypeError("workarea values are stored through normalize_value, never as floats")
    if kind in {"numeric", "decimal"} and isinstance(value, Decimal) and not value.is_finite():
        raise ValueError(f"workarea numeric column {column.name!r} requires a finite value")
    if kind in {"numeric", "decimal"} and (
        isinstance(value, bool) or not isinstance(value, (int, Decimal))
    ):
        raise TypeError(f"workarea numeric column {column.name!r} requires Decimal or integer")
    if kind in {"integer", "int", "bigint", "smallint"} and (
        isinstance(value, bool) or not isinstance(value, int)
    ):
        raise TypeError(f"workarea integer column {column.name!r} requires an integer")
    if kind in {"text", "key"} and not isinstance(value, str):
        raise TypeError(f"workarea text/key column {column.name!r} requires text")
    if kind == "uuid" and not isinstance(value, uuid.UUID):
        raise TypeError(f"workarea UUID column {column.name!r} requires uuid.UUID")
    if kind == "boolean" and not isinstance(value, bool):
        raise TypeError(f"workarea boolean column {column.name!r} requires bool")
    if kind == "date" and (
        not isinstance(value, date) or isinstance(value, datetime)
    ):
        raise TypeError(f"workarea date column {column.name!r} requires date")
    if kind in {
        "timestamp",
        "timestamp without time zone",
        "timestamptz",
        "timestamp with time zone",
    } and not isinstance(value, datetime):
        raise TypeError(f"workarea timestamp column {column.name!r} requires datetime")
    if kind in {"timestamp", "timestamp without time zone"} and value.tzinfo is not None:
        raise TypeError(
            f"workarea timestamp column {column.name!r} requires a naive datetime"
        )
    if kind in {"timestamptz", "timestamp with time zone"} and (
        value.tzinfo is None or value.utcoffset() is None
    ):
        raise TypeError(
            f"workarea timestamp column {column.name!r} requires an aware datetime"
        )
    if kind == "jsonb" and not isinstance(value, (dict, list, str, int, bool)):
        raise TypeError(f"workarea JSONB column {column.name!r} requires JSON-safe data")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def session_factory_or_default(
    session_factory: async_sessionmaker[AsyncSession] | None,
) -> async_sessionmaker[AsyncSession]:
    if session_factory is not None:
        return session_factory
    from shared.db.runtime import get_runtime_session_factory

    return await get_runtime_session_factory()


__all__ = [
    "CAPACITY_ID",
    "WORKAREA_SCHEMA",
    "WorkareaCapacity",
    "WorkareaBusy",
    "WorkareaCapacityExceeded",
    "WorkareaCleanupError",
    "WorkareaCleanupSummary",
    "WorkareaColumn",
    "WorkareaError",
    "WorkareaGeneration",
    "WorkareaGenerationState",
    "WorkareaLimitExceeded",
    "WorkareaLimits",
    "WorkareaReservation",
    "WorkareaStateError",
    "WorkareaUsage",
    "columns",
    "now_utc",
    "quoted_relation",
    "relation_name",
    "session_factory_or_default",
    "type_kind",
    "uuid_value",
    "validate_value",
    "workarea_limits",
]
