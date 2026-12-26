"""Round-trip build check for cross-database aggregates (Bug-10329, Bug-10371).

Owner decision (``docs/questions/questions_route-parity.md``): while an aggregate is
built from another database, every numeric column is totalled exactly as the rows pass
through; after the write, the same totals are read back from the stored table. A value
the storage type changed (rounded to whole numbers, overflowed, truncated) makes the
totals differ, and the build fails: the aggregate is not used — queries are answered
from the source — and the refresh records why.

The check also counts rows and compares an unordered SHA-256 fingerprint of complete,
type-normalized rows. Matching fingerprints are collision-resistant evidence, not an
absolute proof of row identity. Both comparisons describe the transferred rows, so a
live source changing later cannot raise a false alarm. Exact numeric totals must match
to the last digit; a floating-point column, or floating-point values stored in an exact
column, may differ only within constitution 4.14's 12 significant digits.

Same-database builds (``CREATE TABLE AS SELECT``) do not need this check: the stored
values are the source database's own aggregate results.

Pockets use the same row count and fingerprint with native values. Their staging
types may change between batches, so the check compares values without coercing
them to a provisional type. Matching complete rows also establishes matching totals.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import MAX_EMAX, MAX_PREC, MIN_EMIN, Decimal, ROUND_HALF_UP, localcontext
from hashlib import sha256
from datetime import date, datetime, time, timezone
from typing import Any, AsyncIterator, Mapping, Sequence

import sqlglot

from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT

_FINGERPRINT_MODULUS = 1 << 256
_DIALECT = CONNECTOR_TO_SQLGLOT_DIALECT
ROUND_TRIP_MISMATCH_REASON = "does not hold exactly what the source returned"


def _exact_context():
    """Bug-10475: totals are compared to the last digit, so they are summed
    without rounding (the default context keeps only 28 digits)."""
    return localcontext(prec=MAX_PREC, Emax=MAX_EMAX, Emin=MIN_EMIN)


class AggregateRoundTripMismatch(RuntimeError):
    """The stored copy does not hold the values read from the source."""


@dataclass
class _Column:
    name: str
    exact: bool
    scale: int | None
    total: Decimal = Decimal(0)
    count: int = 0
    saw_float: bool = False


def _numeric_kind(type_sql: str, connector: str) -> tuple[bool, int | None] | None:
    """``(exact, scale)`` for a numeric stored type, ``None`` for any other type."""
    try:
        built = sqlglot.exp.DataType.build(type_sql, dialect=_DIALECT.get(connector, connector))
    except Exception:
        return None
    data_type = sqlglot.exp.DataType
    if built.this in data_type.FLOAT_TYPES or built.this == data_type.Type.UDOUBLE:
        return (False, None)
    if built.this in data_type.INTEGER_TYPES:
        return (True, 0)
    if built.this in data_type.REAL_TYPES:
        params = [p for p in built.expressions if isinstance(p, sqlglot.exp.DataTypeParam)]
        if len(params) >= 2:
            return (True, int(params[1].name))
        if len(params) == 1:
            return (True, 0)
        return (True, None)  # scale not fixed (PostgreSQL NUMERIC): exact at any scale
    return None


def _value_kind(type_sql: str, connector: str) -> str:
    """The target type used to canonicalize non-numeric connector values."""
    try:
        built = sqlglot.exp.DataType.build(type_sql, dialect=_DIALECT.get(connector, connector))
    except Exception:
        return "other"
    name = built.this.name
    if name in {"DATE", "TIME", "TIMETZ", "TIMESTAMP", "TIMESTAMPTZ", "DATETIME"}:
        return name
    if name in {"BOOLEAN", "BOOL"}:
        return "BOOLEAN"
    if name in {"BINARY", "VARBINARY", "BLOB"}:
        return "BINARY"
    return "other"


@dataclass
class RoundTripCheck:
    """Observe numeric totals and the unordered, typed rows sent to storage."""

    column_defs: Sequence[tuple[str, str | None]]
    target_connector: str
    artifact_kind: str = "Aggregate"
    columns: dict[str, _Column] = field(default_factory=dict)
    rows: int = 0
    fingerprint: int = 0
    _types: list[tuple[str, tuple[bool, int | None] | None, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        for name, type_sql in self.column_defs:
            kind = _numeric_kind(type_sql, self.target_connector) if type_sql is not None else None
            value_kind = _value_kind(type_sql, self.target_connector) if type_sql is not None else "native"
            self._types.append((name, kind, value_kind))
            if kind is not None:
                self.columns[name] = _Column(name=name, exact=kind[0], scale=kind[1])

    def _row_fingerprint(self, row: Mapping[str, Any]) -> int:
        digest = sha256()
        for name, kind, value_kind in self._types:
            if name not in row:
                raise AggregateRoundTripMismatch(f"{self.artifact_kind} row is missing column {name}")
            value = row[name]
            if value is None:
                token = b"N"
            elif kind is not None and not isinstance(value, bool):
                exact, scale = kind
                if exact:
                    number = Decimal(repr(value) if isinstance(value, float) else str(value))
                    # A floating source written to a fixed-scale exact target is
                    # rounded by the target. Exact source values are never rounded here.
                    if isinstance(value, float) and scale is not None:
                        with localcontext() as context:
                            context.prec = max(50, len(number.as_tuple().digits) + scale + 2)
                            number = number.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
                    token = _exact_number_token(number)
                else:
                    token = b"F" + float(value).hex().encode("ascii")
            elif value_kind == "BOOLEAN":
                if isinstance(value, str):
                    normalized = value.lower()
                    if normalized not in {"true", "false", "t", "f", "1", "0"}:
                        raise AggregateRoundTripMismatch(f"Invalid boolean value in {name}")
                    truth = normalized in {"true", "t", "1"}
                else:
                    truth = bool(value)
                token = b"B1" if truth else b"B0"
            elif value_kind == "DATE":
                token = b"T" + (value.date() if isinstance(value, datetime) else date.fromisoformat(str(value))).isoformat().encode("ascii")
            elif value_kind in {"TIMESTAMP", "TIMESTAMPTZ", "DATETIME"}:
                stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                stamp = stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp
                token = b"T" + stamp.isoformat().encode("ascii")
            elif value_kind in {"TIME", "TIMETZ"}:
                clock = value if isinstance(value, time) else time.fromisoformat(str(value))
                token = b"T" + clock.isoformat().encode("ascii")
            elif value_kind == "BINARY":
                token = b"X" + bytes(value)
            elif isinstance(value, bool):
                token = b"B1" if value else b"B0"
            elif isinstance(value, (bytes, bytearray, memoryview)):
                token = b"X" + bytes(value)
            elif isinstance(value, datetime):
                stamp = value.astimezone(timezone.utc) if value.tzinfo else value
                token = b"T" + stamp.isoformat().encode("utf-8")
            elif isinstance(value, (date, time)):
                token = b"T" + value.isoformat().encode("utf-8")
            elif value_kind == "native" and isinstance(value, (int, Decimal)):
                token = _exact_number_token(Decimal(value))
            elif value_kind == "native" and isinstance(value, float):
                token = b"F" + value.hex().encode("ascii")
            elif value_kind == "native" and not isinstance(value, str):
                raise AggregateRoundTripMismatch(f"Pocket value type {type(value).__name__} cannot be verified")
            else:
                token = b"S" + str(value).encode("utf-8")
            digest.update(len(token).to_bytes(8, "big"))
            digest.update(token)
        return int.from_bytes(digest.digest(), "big")

    def observe(self, batch: Sequence[Mapping[str, Any]]) -> None:
        with _exact_context():
            self._observe(batch)

    def _observe(self, batch: Sequence[Mapping[str, Any]]) -> None:
        for row in batch:
            if self.artifact_kind == "Pocket" and len(row) != len(self._types):
                raise AggregateRoundTripMismatch("Pocket result columns changed during the copy")
            self.rows += 1
            self.fingerprint = (self.fingerprint + self._row_fingerprint(row)) % _FINGERPRINT_MODULUS
            for column in self.columns.values():
                value = row.get(column.name)
                if value is None or isinstance(value, bool):
                    continue
                if isinstance(value, float):
                    column.saw_float = True
                    value = Decimal(repr(value))
                elif not isinstance(value, Decimal):
                    value = Decimal(str(value))
                column.total += value
                column.count += 1

    async def wrap(self, batches: AsyncIterator[list[dict]]) -> AsyncIterator[list[dict]]:
        async for batch in batches:
            self.observe(batch)
            yield batch

    def totals_sql(self, table_ref: str) -> str | None:
        """Canonical PostgreSQL; translated once when sent (``read_stored_totals``)."""
        if not self.columns:
            return None
        from shared.connector_qualify import quote_identifier

        parts = [
            f'SUM({quote_identifier("postgresql", name)}) AS {quote_identifier("postgresql", name)}'
            for name in self.columns
        ]
        return f"SELECT {', '.join(parts)} FROM {table_ref}"

    def mismatches(self, stored: Mapping[str, Any]) -> list[str]:
        with _exact_context():
            return self._mismatches(stored)

    def _mismatches(self, stored: Mapping[str, Any]) -> list[str]:
        from shared.connection_behaviour import same_answer

        problems = []
        for column in self.columns.values():
            raw = stored.get(column.name)
            if raw is None:
                if column.count:
                    problems.append(f"{column.name}: read {column.total}, stored nothing")
                continue
            kept = Decimal(repr(raw)) if isinstance(raw, float) else Decimal(str(raw))
            if column.exact and not column.saw_float:
                matches = kept == column.total
            else:
                matches = same_answer(str(kept), str(column.total), approximate=True)
            if not matches:
                problems.append(
                    f"{column.name}: read {column.total} from the source, "
                    f"stored total {kept}"
                )
        return problems

    def verify(
        self, stored: Mapping[str, Any], *, aggregate: str,
        stored_rows: int, stored_fingerprint: int,
    ) -> None:
        problems = self.mismatches(stored)
        if stored_rows != self.rows:
            problems.append(f"row count: read {self.rows} from the source, stored {stored_rows}")
        if stored_fingerprint != self.fingerprint:
            problems.append("stored key/value rows differ from the transferred rows")
        if problems:
            raise AggregateRoundTripMismatch(
                f"{self.artifact_kind} {aggregate} {ROUND_TRIP_MISMATCH_REASON} "
                "and was refused (queries are answered from the source if no verified copy is available): "
                + "; ".join(problems[:5])
            )


def _exact_number_token(value: Decimal) -> bytes:
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return b"D" + ("0" if value == 0 else rendered).encode("ascii")


async def read_stored_totals(
    target_conn: Any,
    check: RoundTripCheck,
    table_ref: str,
    *,
    tenant_session: Any = None,
) -> dict[str, Any]:
    """The per-column totals of the stored table, translated once and read
    through the shared executor."""
    sql = check.totals_sql(table_ref)
    if sql is None:
        return {}
    from shared.semantic.materialization_plan import render_materialization_statement
    from shared.source_executor import open_source_connection

    sql = render_materialization_statement(sql, target_connector=check.target_connector)
    # The totals query has one row; consume EOF so the threaded reader finishes
    # (and reports any read error) before the connection starts closing.
    first_row = None
    async with open_source_connection(
        target_conn, purpose="aggregate_round_trip", tenant_session=tenant_session,
    ) as conn:
        async for batch in conn.fetch_batched(sql, batch_size=1):
            if batch and first_row is None:
                first_row = dict(batch[0])
    return first_row if first_row is not None else {}


async def read_stored_rows(
    target_conn: Any,
    check: RoundTripCheck,
    table_ref: str,
    *,
    tenant_session: Any = None,
) -> tuple[int, int]:
    """Fingerprint every stored row via the same executor and column order."""
    from shared.connector_qualify import quote_identifier
    from shared.semantic.materialization_plan import render_materialization_statement
    from shared.source_executor import open_source_connection

    columns = ", ".join(quote_identifier("postgresql", name) for name, _, _ in check._types)
    sql = render_materialization_statement(
        f"SELECT {columns} FROM {table_ref}", target_connector=check.target_connector,
    )
    rows = 0
    fingerprint = 0
    async with open_source_connection(
        target_conn, purpose="aggregate_round_trip", tenant_session=tenant_session,
    ) as conn:
        async for batch in conn.fetch_batched(sql, batch_size=20_000):
            for row in batch:
                rows += 1
                fingerprint = (fingerprint + check._row_fingerprint(row)) % _FINGERPRINT_MODULUS
    return rows, fingerprint


def stored_table_ref(schema: str, table: str, target_project: str | None = None) -> str:
    """The live table reference in canonical PostgreSQL (project first when given)."""
    from shared.connector_qualify import quote_identifier

    parts = [part for part in (target_project, schema, table) if part]
    return ".".join(quote_identifier("postgresql", part) for part in parts)


async def check_cross_database_build(
    target_conn: Any,
    check: RoundTripCheck,
    schema: str,
    table: str,
    *,
    aggregate: str,
    target_project: str | None = None,
    tenant_session: Any = None,
) -> None:
    """Compare totals, row count and typed row multiset before publication."""
    table_ref = stored_table_ref(schema, table, target_project)
    stored = await read_stored_totals(
        target_conn, check, table_ref,
        tenant_session=tenant_session,
    )
    stored_rows, fingerprint = await read_stored_rows(
        target_conn, check, table_ref, tenant_session=tenant_session,
    )
    check.verify(stored, aggregate=aggregate, stored_rows=stored_rows, stored_fingerprint=fingerprint)
