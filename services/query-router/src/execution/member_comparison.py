"""Request-local input for comparisons of already-governed text keys."""
from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from heapq import nlargest

from shared.source_executor import BIGQUERY_REQUEST_MAX_BYTES

MemberKey = str | None
MEMBER_KEYS_PARAMETER = "tessallite_member_keys"
MEMBER_ANCHOR = "_tessallite_member_anchor"


def _utf8(value: MemberKey) -> int:
    return len(value.encode("utf-8")) if value is not None else 0


def _json_element(value: MemberKey) -> int:
    return len(json.dumps(value)) + 16


def _bigquery_element(value: MemberKey) -> int:
    # The SDK encodes each array value as an object, separated by comma-space.
    return len(json.dumps({"value": value})) + 2


def _literal_row(value: MemberKey) -> int:
    # Allow for the escaped literal, row syntax and ordinal.
    return _utf8(value) + (value.count("'") + value.count("\\") if value is not None else 0) + 64


def _redshift_row(value: MemberKey) -> int:
    # SUPER batches encode whole rows as JSON before escaping the SQL literal.
    return _literal_row(json.dumps(value, ensure_ascii=False))


def _odbc_value(value: MemberKey) -> int:
    return (len(value.encode("utf-16-le")) if value is not None else 0) + 32


@dataclass(frozen=True)
class MemberTransport:
    value_size: Callable[[MemberKey], int]
    max_payload: int
    statement_bytes: int | None = None
    max_rows: int | None = None

    def windows(self, keys: list[MemberKey]) -> tuple[dict[MemberKey, int], int]:
        sizes = {key: self.value_size(key) for key in keys}
        # Prefer modest comparison windows, but always allow a larger window
        # when two admissible keys need one. Only the wire ceiling is absolute.
        budget = min(self.max_payload, max(_PREFERRED_BATCH_BYTES, sum(nlargest(2, sizes.values()))))
        return sizes, budget


_PREFERRED_BATCH_BYTES = 8_000_000
_TRANSPORTS = {
    # PostgreSQL binary text[] has a four-byte length per element and a
    # 20-byte header. Its 1 GB field/message ceiling includes that framing.
    "postgresql": MemberTransport(lambda value: _utf8(value) + 4, 1_000_000_000 - 64),
    # The driver measures the complete request once the governed SQL is rendered.
    "bigquery": MemberTransport(_bigquery_element, BIGQUERY_REQUEST_MAX_BYTES, 1_000_000),
    "redshift": MemberTransport(_redshift_row, 14_000_000, 16_000_000),
    "snowflake": MemberTransport(_json_element, 64 * 1024**2),
    # SQL Server's prepared RPC permits 2,100 parameters including framing.
    # Unicode long parameters are transmitted as UTF-16, outside the SQL text.
    "sqlserver": MemberTransport(_odbc_value, 2_000_000_000, max_rows=2_098),
    "databricks": MemberTransport(_json_element, 16 * 1024**2),
    # HiveServer2 transports Spark's rendered statement as a Thrift message.
    "hadoop_spark": MemberTransport(_literal_row, 99 * 1024**2, 100 * 1024**2),
}


def member_transport(connector: str) -> MemberTransport:
    return _TRANSPORTS[connector]


@dataclass(frozen=True)
class NativeMemberInput:
    declaration: str
    connector: str
    keys: list[MemberKey] | None


_NATIVE_MEMBER_INPUT: ContextVar[NativeMemberInput | None] = ContextVar(
    "tessallite_native_member_input", default=None,
)


@contextmanager
def native_member_input(
    declaration: str, connector: str, keys: list[MemberKey] | None = None,
) -> Iterator[None]:
    token = _NATIVE_MEMBER_INPUT.set(NativeMemberInput(declaration, connector, keys))
    try:
        yield
    finally:
        _NATIVE_MEMBER_INPUT.reset(token)


def active_member_input() -> NativeMemberInput | None:
    return _NATIVE_MEMBER_INPUT.get()


def member_execution_options(sql: str, connector: str) -> dict:
    """Send the active input through the normal routed source driver."""
    member_input = active_member_input()
    if member_input is None or member_input.keys is None:
        return {}
    from src.ir.logical_query import ResultTooLargeError

    if connector != member_input.connector:
        raise ValueError("Shared text comparison reached a different source connector")
    keys = member_input.keys
    statement_bytes = member_transport(connector).statement_bytes
    if statement_bytes is not None and len(sql.encode("utf-8")) > statement_bytes:
        raise ResultTooLargeError("Shared text comparison exceeds the source statement size limit.")
    if connector == "bigquery":
        return {"bigquery_string_arrays": {MEMBER_KEYS_PARAMETER: keys}}
    if connector == "postgresql":
        return {"source_parameters": (keys,)}
    if connector == "sqlserver":
        return {"source_parameters": tuple(keys)}
    if connector in {"snowflake", "databricks"}:
        return {"source_parameters": (json.dumps(keys, separators=(",", ":")),)}
    return {}
