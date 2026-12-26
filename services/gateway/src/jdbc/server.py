"""
PostgreSQL wire protocol TCP server.

Listens on JDBC_PORT (default 5433). JDBC clients (psycopg2, pgJDBC, DBeaver)
connect using:

  host=gateway, port=5433, database=<tenant_slug>, user=<email>, password=<password>

Optional startup parameter: model_id=<uuid> (passed via JDBC URL properties).

Authentication: the password field is treated as a plain password. The gateway
exchanges it for a JWT via model-service /auth/login using the email (user field)
and tenant_slug (database field). For backwards compatibility, if the password
looks like a JWT (starts with "ey"), it is validated directly without a login call.

Protocol subset supported:
  - SSLRequest → negotiate TLS when enabled, otherwise deny ('N')
  - StartupMessage → AuthOK + ParameterStatus + BackendKeyData + ReadyForQuery
  - Query ('Q') → RowDescription + DataRow* + CommandComplete + ReadyForQuery
  - Terminate ('X') → close connection

Unknown frontend messages → ErrorResponse + ReadyForQuery (no disconnect).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import math
import os
import re
import ssl
import struct
import threading
import time
import weakref
from decimal import Decimal, InvalidOperation
from typing import Optional

import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.scope import Scope, traverse_scope

from shared.config.bootstrap import resolve_system_env_default_int, system_snapshot_get
from shared.config.settings import get_settings
from shared.connector_qualify import render_node
from shared.sqlglot_compat import PgCataloguePostgres, pg_cast_target_name
from shared.sqlglot_postgres_functions import postgres_binary_literal
from src.auth.base import (
    SessionTokenExpired,
    SessionValidationUnavailable,
    TokenPayload,
    validate_session_upstream,
    verify_jwt_token,
)
from src.dax import credential_cache
from src.jdbc.catalogue import (
    _OID_VARCHAR, _TYPE_OID_TO_NAME, _type_oid, CatalogueDB, CatalogueQueryError,
    result_field_bytes, result_row_bytes,
)
from src.jdbc.catalogue_sql import (
    _FUNCTION_TYPES, _function_name, array_element_oid, figure_name, numeric_literal_oid, type_oid_by_name,
)
from src.jdbc.pg_catalogue_layout import reported_server_version, setting as pg_setting
from shared.semantic.kpi_rowset import infer_kpi_query_output_types
from shared.semantic.pg_numeric import NumericError, PG_OVERFLOW, numeric_error_sqlstate
from src.jdbc.constant_numeric import numeric_value
from src.jdbc import catalogue_functions, protocol as proto
from src.jdbc.throttle import get_governor
from src import request_timing
from shared.metrics import GATEWAY_JDBC_CONNECT_DURATION, RATE_LIMIT_REJECTIONS
from src import router_client
from src.router_client import (
    GatewayQueryRateLimitExceeded,
    ModelAccessRefused,
    ModelMetadataUnavailable,
    QueryByteCeilingExceeded,
    QueryRouterError,
    admitted_query_bearer,
    check_gateway_query_ingress,
    execute_query,
    fetch_model_metadata,
    list_all_models_for_tenant,
    listing_incomplete_for_project,
    login_for_token,
)

logger = logging.getLogger(__name__)
settings = get_settings()


def _is_explicit_auth_rejection(exc: BaseException) -> bool:
    """Return true only when the login authority explicitly rejected auth."""
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None) in (401, 403)


def _login_failure_sqlstate(exc: BaseException) -> str:
    """Map a password-login failure without accusing valid credentials.

    Only an explicit 401/403 from the login authority is a credential
    rejection. A 429 is an upstream resource decision and uses the same
    connection-resource SQLSTATE as the JDBC admission governor. Transport,
    timeout, 5xx, malformed-success, and unknown internal failures all fail
    closed as temporary connection faults.
    """
    if _is_explicit_auth_rejection(exc):
        return "28000"
    response = getattr(exc, "response", None)
    if getattr(response, "status_code", None) == 429:
        return "53300"
    return "08006"


class SessionRevokedError(Exception):
    """Raised mid-connection when an already-open JDBC session has been revoked.

    G2 / grok F-001-01: a long-lived pooled JDBC connection reuses the JWT it
    authenticated with for every query. If the user is later deactivated,
    demoted, or their token_version is bumped, the connection must stop serving
    queries. The query paths write a SQLSTATE 28000 ErrorResponse and then raise
    this so ``handle_client`` closes the socket (fail-closed + connection close),
    mirroring how XMLA re-validates inside each SOAP request handler.
    """


class SessionExpiredError(SessionRevokedError):
    """Raised when the signed session credential reached its expiry."""


class SessionAuthorityUnavailableError(Exception):
    """Raised when a long-lived JDBC session cannot be revalidated."""


_ssl_context: ssl.SSLContext | None = None

# Connection counter — used as fake PID for BackendKeyData
_conn_counter = 0
_conn_counter_lock = threading.Lock()  # M-06 fix: protect concurrent increment

# Gateway-owned, per-replica cancellation registry. The PID and random secret
# bind cancellation to the owning connection across tenants. At most one
# task per admitted session, removed when that operation ends. A restart
# drops the sessions and their tasks; a cancel must reach the same replica.
# At most one per admitted connection (GATEWAY_JDBC_MAX_CONNECTIONS)
# on this replica. The PID/secret pair selects the owning connection.
# Statement exit removes it. Restart disconnects clients and drops the map.
_inflight_tasks: dict[tuple[int, int], asyncio.Task] = {}

_PARAM_PLACEHOLDER_RE = re.compile(r"(?<![\w$])\$([0-9]+)")

# Bug-8108: portal row-buffer cap. ``_execute_for_extended`` materialises the
# full result before Describe/Execute can page it out — PortalSuspended bounds
# how many rows go on the wire per Execute call, not how many the gateway
# buffers in memory to serve those calls. Cap the buffer and fail closed with
# SQLSTATE 54000 (program_limit_exceeded) rather than accept unbounded memory
# growth. The cap is a CONFIG value, never a hard-coded literal: same
# three-tier resolution (hot-reloadable system setting, then env var, then
# this constant) as ``router_client._query_byte_ceiling``.
_DEFAULT_PORTAL_ROW_BUFFER_CAP = 50_000

# DataRows written between two waits for the client to drain them, so a
# result is never queued whole in the transport buffer.
_WRITE_DRAIN_ROWS = 64

# Catalogue statements run on their own small pool, never on the default
# executor that the JDBC liveness probe uses, so slow metadata statements from
# any number of connections cannot starve the probe. Each statement is bounded
# by its deadline (``gateway.jdbc_catalogue_statement_timeout_seconds``).
_CATALOGUE_WORKERS = 4
_CATALOGUE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=_CATALOGUE_WORKERS, thread_name_prefix="jdbc-catalogue",
)
# One slot per catalogue worker. A statement waits for a slot before it is
# handed to the pool and holds it until its worker is done with it, so the
# pool never holds more statements than it has workers, and a statement
# stopped while it waits leaves nothing behind.
_CATALOGUE_SLOTS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, tuple]" = (
    weakref.WeakKeyDictionary()
)


def _catalogue_slots() -> asyncio.Semaphore:
    """The running loop's slots for the current catalogue pool."""
    loop = asyncio.get_running_loop()
    held = _CATALOGUE_SLOTS.get(loop)
    if held is None or held[0] is not _CATALOGUE_EXECUTOR:
        held = (_CATALOGUE_EXECUTOR, asyncio.Semaphore(_CATALOGUE_WORKERS))
        _CATALOGUE_SLOTS[loop] = held
    return held[1]

# Seconds to reuse a JDBC catalogue whose live revisions have been verified.
_DEFAULT_CATALOGUE_CLS_TTL = 60


def _catalogue_cls_ttl() -> int:
    """Resolve the catalogue CLS revalidation TTL in seconds (Bug-10130).

    System setting ``gateway.catalogue_cls_ttl`` first, then the
    ``GATEWAY_CATALOGUE_CLS_TTL`` env/Settings field, then 60.

    ``0`` also rechecks persona choices on every catalogue request.
    """
    return resolve_system_env_default_int(
        "gateway.catalogue_cls_ttl",
        settings.GATEWAY_CATALOGUE_CLS_TTL,
        _DEFAULT_CATALOGUE_CLS_TTL,
    )


def _portal_row_buffer_cap() -> int:
    """Resolve the JDBC portal row-buffer cap (Bug-8108).

    Three-tier resolution: an explicitly-stored hot-reloadable
    ``system_settings`` value first, then the
    ``GATEWAY_JDBC_PORTAL_ROW_BUFFER_CAP`` env/Settings field, then the
    registry default (50,000).

    Bug-8108 F3: the previous implementation read ``system_snapshot_get``,
    which folds the registry default in for an ABSENT stored value — so the
    function always returned at the first tier and the advertised env var was
    unreachable. ``resolve_system_env_default_int`` consults the EXPLICIT
    stored value, so an unset system row falls through to the env tier, and it
    rejects a negative env value instead of treating it as "disabled".
    """
    return resolve_system_env_default_int(
        "gateway.jdbc_portal_row_buffer_cap",
        settings.GATEWAY_JDBC_PORTAL_ROW_BUFFER_CAP,
        _DEFAULT_PORTAL_ROW_BUFFER_CAP,
    )


# Retained connection state (GATEWAY_JDBC_SESSION_STATE_MAX_BYTES): each
# statement, portal and setting is charged this beside its text, so many small
# entries still use up the allowance and the entry count stays bounded.
_SESSION_STATE_ENTRY_CHARGE = 256


def _statement_state_size(
    name: str, sql: str, param_count: int, declared_count: int, result_count: int = 0,
) -> int:
    return (
        _SESSION_STATE_ENTRY_CHARGE + len(name) + len(sql or "")
        + 4 * (param_count + declared_count + result_count)
    )


def _description_state_size(cols) -> int:
    return sum(len(str(col[0])) + 4 for col in cols or ())


def _portal_state_size(name: str, portal: dict) -> int:
    # A portal keeps its own copy of the statement name it was bound from.
    statement_name = portal.get("statement", ("",))[0]
    return (
        _SESSION_STATE_ENTRY_CHARGE + len(name) + len(statement_name)
        + len(portal.get("sql") or "")
        + len(portal.get("param_sql") or "") + 2 * len(portal.get("formats") or ())
        + 4 * len(portal.get("param_oids") or ())
        + _description_state_size(portal.get("cols"))
    )


def _setting_state_size(key: str, value: str) -> int:
    return _SESSION_STATE_ENTRY_CHARGE + len(key) + len(value)


# A catalogue statement that was stopped (57014) or refused for its size
# (54000) fails as itself, on Describe and Bind as on Execute: it is never
# reported as a statement with no result or an unavailable shape.
_STATEMENT_STOP_SQLSTATES = frozenset({"57014", "54000"})

# A catalogue statement naming a relation, column or function the catalogue
# does not have fails the same way whatever its parameters are bound to, so
# a parameterised Describe reports it rather than describing no result.
_CATALOGUE_OBJECT_SQLSTATES = frozenset({"42P01", "42703", "42883"})


def _raise_statement_stop(err: tuple[str, str] | None) -> None:
    if err is not None and err[1] in _STATEMENT_STOP_SQLSTATES:
        raise CatalogueQueryError(err[0], err[1])


_LOOKER_CLIENT_KINDS = frozenset({"looker_cloud"})
# Bug-9127: frontend messages that start (or continue) a timed query cycle:
# Simple Query, and the extended protocol's Parse/Bind/Describe/Execute.
_QUERY_CYCLE_MESSAGES = frozenset({"Q", "P", "B", "D", "E"})
_LOOKER_DISABLED = "Looker gateway support is disabled on this deployment."


def _client_kind_from_application_name(application_name: str | None) -> str | None:
    """Map declared PostgreSQL client application names to telemetry labels."""
    normalized = (application_name or "").strip().lower()
    if "looker studio" in normalized or "data studio" in normalized:
        return "looker_studio"
    if "looker" in normalized:
        return "looker_cloud"
    return None


def _client_kind_from_sql(
    sql: str,
    generated_relations: set[str] | None = None,
    model_relations: dict[str, str] | None = None,
) -> str | None:
    """Detect only SQL signatures owned by this integration.

    Table-scoped ``<model>__<table>`` relations are emitted exclusively for
    LookML projects, so this is a stable Cloud Core signal. Studio probe
    signatures remain unset until live capture supplies evidence.
    """
    candidates = {
        name.casefold()
        for name in PGWireServer._extract_tables_via_sqlglot(sql)
        if "__" in name
    }
    if generated_relations is not None:
        generated = {name.casefold() for name in generated_relations}
        if model_relations and candidates - generated:
            from shared.catalog_naming import jdbc_adapter_relation_name

            # Consumer catalogues carry no adapter graph. Recognize the
            # reserved spelling for a served model without asking for it.
            ordinary = {name.casefold() for name in model_relations}
            prefixes = tuple(
                jdbc_adapter_relation_name(slug, "table").removesuffix("table")
                for slug in set(model_relations.values()) if not slug.startswith("@")
            )
            generated.update(name for name in candidates - ordinary if name.startswith(prefixes))
        candidates.intersection_update(generated)
    return "looker_cloud" if candidates else None


def _param_placeholders(sql: str) -> list[tuple[int, int, int]]:
    """Return (start, exclusive end, parameter number) for SQL parameters only.

    Mask candidate digits with spaces in a same-length tokenizer input:
    sqlglot otherwise mistakes ``$1,$2`` for a dollar-quote delimiter. Digits
    cannot start a PostgreSQL dollar-quote tag, and masking them changes no
    comment or string boundary. Only PARAMETER tokens authorize edits to the
    original SQL; identifiers, strings and comments remain untouched.
    """
    if "$" not in sql:
        return []
    masked = _PARAM_PLACEHOLDER_RE.sub(lambda m: "$" + " " * len(m.group(1)), sql)
    placeholders = []
    for token in sqlglot.tokenize(masked, read="postgres"):
        if token.token_type == TokenType.PARAMETER:
            match = _PARAM_PLACEHOLDER_RE.match(sql, token.start)
            if match:
                digits = match.group(1).lstrip("0") or "0"
                limit = proto.MAX_BIND_PARAMETERS
                if len(digits) > len(str(limit)) or int(digits) > limit:
                    raise proto.ParamDecodeError(
                        f"Parameter number exceeds the Bind limit of {limit}.", sqlstate="54000",
                    )
                if digits == "0":
                    raise proto.ParamDecodeError("There is no parameter $0.", sqlstate="42P02")
                placeholders.append((match.start(), match.end(), int(digits)))
    return placeholders


def _separate_param_placeholders(sql: str) -> str:
    """Put a space after each ``$N`` placeholder that touches the next token.

    Bug-9235: sqlglot's PostgreSQL tokenizer reads ``$1,$2`` (and ``$1=$2``,
    ``f($1,$2)``) as the start of a dollar-quoted string and fails, so the
    gateway could not derive the statement's result shape before Bind and
    answered Describe with NoData; asyncpg then rejected the rows. The added
    whitespace is outside string literals and quoted identifiers, so the
    statement's meaning is unchanged.
    """
    out: list[str] = []
    pos = 0
    for _, end, _ in _param_placeholders(sql):
        out.append(sql[pos:end])
        if end < len(sql) and not sql[end].isspace():
            out.append(" ")
        pos = end
    out.append(sql[pos:])
    return "".join(out)


def _count_param_placeholders(sql: str) -> int:
    """Return the highest SQL parameter number, excluding comments and strings."""
    return max((number for _, _, number in _param_placeholders(sql)), default=0)


_PARAM_COMPARISONS = (
    exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE,
)
_PARAM_ARITHMETIC = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)
_PARAM_NUMERIC_OIDS = {
    proto.OID_INT2, proto.OID_INT4, proto.OID_INT8,
    proto.OID_FLOAT4, proto.OID_FLOAT8, proto.OID_NUMERIC,
}


def _parameter_type_oids(
    sql: str, declared_oids: list[int] | None,
    relation_columns: dict[str, list[dict]] | None = None,
) -> list[int]:
    """Infer opportunistically; unsupported AST shapes retain client declarations."""
    declared = declared_oids or []
    count = max(_count_param_placeholders(sql), len(declared))
    oids = [declared[i] if i < len(declared) else 0 for i in range(count)]
    try:
        return _infer_parameter_type_oids(sql, oids, relation_columns)
    except Exception:
        # Discard any partial inference without allocating a second array.
        for i in range(count):
            oids[i] = declared[i] if i < len(declared) else 0
        return oids


def _infer_parameter_type_oids(
    sql: str, oids: list[int],
    relation_columns: dict[str, list[dict]] | None = None,
) -> list[int]:
    """Fill the admitted OIDs from casts and governed Describe types."""
    count = len(oids)
    if not count or all(oids):
        return oids
    try:
        tree = annotate_types(sqlglot.parse_one(sql, read=PgCataloguePostgres), dialect="postgres")
    except Exception:
        return oids

    # Resolve against each SQL scope's own governed relation fields. A bare
    # name shared by two sources has no type here; binding belongs to the router.
    from sqlglot.optimizer.scope import traverse_scope

    relations = {name.lower(): cols for name, cols in (relation_columns or {}).items()}
    column_types: dict[int, str] = {}
    try:
        for scope in traverse_scope(tree):
            sources: dict[str, dict[str, str]] = {}
            for alias, (_node, source) in scope.selected_sources.items():
                if not isinstance(source, exp.Table):
                    continue
                name = source.name.lower()
                fields = relations.get(name) or relations.get(f"@{name}") or []
                sources[alias.lower()] = {
                    str(field["name"]).lower(): str(field.get("data_type") or "text")
                    for field in fields if field.get("name")
                }
            for column in scope.columns:
                if not column.name or isinstance(column.this, exp.Star):
                    continue
                name = column.name.lower()
                if column.table:
                    field_type = sources.get(column.table.lower(), {}).get(name)
                    if field_type is not None:
                        column_types[id(column)] = field_type
                else:
                    matches = [fields[name] for fields in sources.values() if name in fields]
                    if len(matches) == 1:
                        column_types[id(column)] = matches[0]
    except Exception:
        # Type inference is advisory; an unsupported SQLGlot scope must not
        # reject a statement that the governed router can bind and execute.
        column_types.clear()
    candidates: dict[int, list[tuple[int, int]]] = {}
    # SQLGlot's default breadth-first walk can visit a later AND operand
    # before an earlier one; PostgreSQL infers from the first SQL use.
    for parameter in tree.find_all(exp.Parameter, bfs=False):
        if not isinstance(parameter.this, exp.Literal) or not parameter.this.is_number:
            continue
        index = int(parameter.this.this) - 1
        if index < 0 or index >= count or oids[index]:
            continue
        operand: exp.Expression = parameter
        parent = operand.parent
        while isinstance(parent, exp.Paren):
            operand, parent = parent, parent.parent
        inferred, rank = proto.OID_TEXT, 5
        if isinstance(parent, exp.Cast):
            inferred = type_oid_by_name(pg_cast_target_name(parent.args["to"])) or 0
            rank = 1  # Explicit casts take precedence, including unsupported ones.
            if inferred not in proto.INFERABLE_PARAM_OIDS:
                inferred = 0
        else:
            while parent is not None and not isinstance(parent, (exp.Select, exp.Subquery)):
                direct_operand = operand
                while isinstance(direct_operand, exp.Paren):
                    direct_operand = direct_operand.this
                if isinstance(parent, _PARAM_COMPARISONS):
                    sibling = parent.expression if parent.this is operand else parent.this
                    literal = sibling
                    negative = False
                    while isinstance(literal, (exp.Paren, exp.Neg)):
                        if isinstance(literal, exp.Neg):
                            negative = not negative
                        literal = literal.this
                    if isinstance(literal, exp.Column) and direct_operand is parameter:
                        field_type = column_types.get(id(literal))
                        if field_type is not None:
                            candidate = _map_type_oid(field_type)
                            if candidate in proto.INFERABLE_PARAM_OIDS:
                                inferred, rank = candidate, 2
                    elif isinstance(literal, exp.Cast) and literal.type is not None:
                        candidate = type_oid_by_name(pg_cast_target_name(literal.type)) or 0
                        if candidate in proto.INFERABLE_PARAM_OIDS and rank > 3:
                            inferred, rank = candidate, 3
                    elif isinstance(literal, exp.Boolean) and rank > 3:
                        inferred, rank = proto.OID_BOOL, 3
                    elif isinstance(literal, exp.Func):
                        name = _function_name(literal)
                        # The catalogue owns fixed PostgreSQL built-in result types.
                        candidate = _FUNCTION_TYPES.get(name or "", 0)
                        if (
                            name not in ("abs", "generate_series")
                            and candidate in proto.INFERABLE_PARAM_OIDS
                            and rank > 3
                        ):
                            inferred, rank = candidate, 3
                    elif isinstance(literal, exp.Literal) and literal.is_number:
                        candidate = numeric_literal_oid(("-" if negative else "") + literal.this)
                        if candidate in proto.INFERABLE_PARAM_OIDS and rank > 3:
                            inferred, rank = candidate, 3
                elif isinstance(parent, (exp.In, exp.Between)) and direct_operand is parameter:
                    field = parent.this
                    if isinstance(field, exp.Column):
                        field_type = column_types.get(id(field))
                        if field_type is not None:
                            candidate = _map_type_oid(field_type)
                            if candidate in proto.INFERABLE_PARAM_OIDS:
                                inferred, rank = candidate, 2
                elif isinstance(parent, _PARAM_ARITHMETIC) and rank > 4:
                    sibling = parent.expression if parent.this is operand else parent.this
                    negative = False
                    while isinstance(sibling, (exp.Paren, exp.Neg)):
                        if isinstance(sibling, exp.Neg):
                            negative = not negative
                        sibling = sibling.this
                    candidate = 0
                    if isinstance(sibling, exp.Literal) and sibling.is_number:
                        candidate = numeric_literal_oid(("-" if negative else "") + sibling.this)
                    elif isinstance(sibling, exp.Cast) and sibling.args.get("to") is not None:
                        candidate = type_oid_by_name(pg_cast_target_name(sibling.args["to"])) or 0
                    elif isinstance(sibling, exp.Column) and id(sibling) in column_types:
                        candidate = _map_type_oid(column_types[id(sibling)])
                    elif isinstance(sibling, exp.Func):
                        name = _function_name(sibling)
                        if name not in ("abs", "generate_series"):
                            candidate = _FUNCTION_TYPES.get(name or "", 0)
                    # NULL and all other untyped operands say nothing about
                    # the parameter. Do not invent NUMERIC from an expression
                    # whose type PostgreSQL leaves unknown.
                    if candidate in _PARAM_NUMERIC_OIDS:
                        inferred, rank = candidate, 4
                operand, parent = parent, parent.parent
        candidates.setdefault(index, []).append((rank, inferred))
    for index, uses in candidates.items():
        winning_rank = min(rank for rank, _oid in uses)
        winning_oids = [oid for rank, oid in uses if rank == winning_rank]
        first = winning_oids[0]
        if any(
            oid != first and not ({oid, first} <= _PARAM_NUMERIC_OIDS)
            for oid in winning_oids[1:]
        ):
            first = proto.OID_TEXT
        # PostgreSQL infers the undeclared parameter from its first usable
        # reference. Later numeric comparisons can coerce that type as needed.
        oids[index] = first
    return oids




def _router_error_sqlstate(exc: QueryRouterError) -> str:
    """SQLSTATE for a query-router error surfaced on the JDBC wire.

    Wave C #5: a 403 from the query-router execute path is an ACCESS DENIAL
    (persona / CLS / RLS), including a query that references a CLS-blocked column.
    Map it to SQLSTATE 42501 (insufficient_privilege) so the uniform CLS contract
    holds across surfaces (REST 403 / JDBC 42501 / XMLA access-denied) and a
    blocked-column query is refused wholesale, never partially served. An explicit
    SQLSTATE from the router still wins.

    Bug-8527: an operational or transient router condition keeps its meaning,
    so a driver or BI tool that classifies by SQLSTATE can retry it instead of
    reading a client syntax error. Any other client error (400/422: parse or
    bind refusal) stays 42601.
    """
    if exc.sqlstate:
        return exc.sqlstate
    status = getattr(exc, "status_code", None)
    mapped = _ROUTER_STATUS_SQLSTATE.get(status)
    if mapped:
        return mapped
    if isinstance(status, int) and status >= 500:
        return "XX000"  # internal_error
    return "42601"


# Bug-8527: query-router HTTP status -> PostgreSQL SQLSTATE, when the router
# gives no explicit SQLSTATE.
_ROUTER_STATUS_SQLSTATE: dict[int, str] = {
    403: "42501",  # insufficient_privilege (persona / CLS / RLS denial)
    408: "57014",  # query_canceled (timeout)
    409: "55000",  # object_not_in_prerequisite_state (e.g. not deployed)
    413: "54000",  # program_limit_exceeded (result size)
    429: "53400",  # configuration_limit_exceeded (request rate)
    502: "58000",  # system_error (source execution failed)
    503: "57P03",  # cannot_connect_now (deployment temporarily unusable)
    504: "57014",  # query_canceled (upstream timeout)
}


def _housekeeping_command_tag(sql: str) -> str:
    """CommandComplete tag for a row-less extended-protocol statement (Bug-6784).

    The same tags the simple-query handler sends for driver housekeeping;
    anything else keeps ``SELECT 0``.
    """
    stripped = _strip_one_terminator(sql or "").upper()
    if stripped.startswith("SET "):
        return "SET"
    transaction = _transaction_command(sql)
    if transaction is not None:
        return transaction[0]
    if stripped.startswith("DEALLOCATE"):
        return "DEALLOCATE"
    if stripped.startswith("DISCARD"):
        return "DISCARD ALL"
    if stripped == "RESET" or stripped.startswith("RESET "):
        return "RESET"
    return "SELECT 0"


def _replace_parameters_with_null(sql: str, param_oids: list[int] | None) -> str | None:
    """Replace each ``$N`` with a typed NULL, leaving tables in place.

    A parameter typed at Parse becomes ``CAST(NULL AS <parameter type>)``;
    an unresolved one becomes ``NULL``. Returns ``None`` when *sql* does not
    parse. Callers that need the FROM-less ``?column?`` name use
    ``_parameter_stand_in_sql``.
    """
    try:
        tree = sqlglot.parse_one(sql, read=PgCataloguePostgres)
    except Exception:
        return None
    if tree is None:
        return None
    oids = param_oids or []

    def _stand_in(node: exp.Expression) -> exp.Expression:
        if not (isinstance(node, exp.Parameter) and isinstance(node.this, exp.Literal)
                and node.this.is_number):
            return node
        idx = int(node.this.this) - 1
        declared = oids[idx] if 0 <= idx < len(oids) else 0
        type_name = _TYPE_OID_TO_NAME.get(declared) if declared else None
        if type_name is None:
            return exp.Null()
        to = exp.DataType.build(type_name, dialect="postgres")
        if type_name == "char":  # the pg_type name of "char"; character is bpchar
            to.meta["pg_quoted_char"] = True
        return exp.Cast(this=exp.Null(), to=to)

    return tree.transform(_stand_in).sql(dialect=PgCataloguePostgres)


def _parameter_stand_in_sql(sql: str, param_oids: list[int] | None) -> str | None:
    """A FROM-less SELECT with each ``$N`` replaced by a typed NULL (Bug-10614).

    A cast in the statement (``$1::int``) or the surrounding expression
    (``1 + $1``) types an undeclared parameter, as PostgreSQL infers it. A
    projection that is only a parameter keeps PostgreSQL's ``?column?`` name.
    Returns ``None`` when *sql* is not a FROM-less SELECT.
    """
    try:
        tree = sqlglot.parse_one(sql, read=PgCataloguePostgres)
    except Exception:
        return None
    if not isinstance(tree, exp.Select) or tree.find(exp.Table):
        return None
    tree.set("expressions", [
        exp.alias_(proj, "?column?", quoted=True)
        if isinstance(proj, exp.Parameter) else proj
        for proj in tree.expressions
    ])
    return _replace_parameters_with_null(tree.sql(dialect=PgCataloguePostgres), param_oids)


def _strip_one_terminator(sql: str) -> str:
    """Strip a single trailing ``;`` statement terminator (Bug-6592 F4).

    Drivers such as psql append ``;`` to housekeeping commands. The
    transaction-command classifiers match on exact strings (``COMMIT``,
    ``ROLLBACK``, ``BEGIN``); without normalising the terminator a ``COMMIT;``
    would not match and transaction-scoped ``SET LOCAL`` state would leak past
    the boundary. Exactly one terminator is removed (an interior ``;`` in a
    literal is never touched — only a lone trailing one).
    """
    stripped = sql.strip()
    if stripped.endswith(";"):
        stripped = stripped[:-1].rstrip()
    return stripped


_TXN_MODE = (
    r"(?:ISOLATION\s+LEVEL\s+(?:SERIALIZABLE|REPEATABLE\s+READ|READ\s+COMMITTED|READ\s+UNCOMMITTED)"
    r"|READ\s+(?:ONLY|WRITE)|(?:NOT\s+)?DEFERRABLE)"
)
_TXN_MODES = rf"{_TXN_MODE}(?:(?:\s*,\s*|\s+){_TXN_MODE})*"
_SAVEPOINT_NAME = r'(?:"(?:[^"]|"")+"|[^\W\d][\w$]*)'
# PostgreSQL's transaction-control grammar: (CommandComplete tag, statement).
_TXN_COMMANDS = tuple(
    (tag, re.compile(pattern, re.IGNORECASE)) for tag, pattern in (
        ("BEGIN", rf"BEGIN(?:\s+(?:WORK|TRANSACTION))?(?:\s+{_TXN_MODES})?"),
        ("START TRANSACTION", rf"START\s+TRANSACTION(?:\s+{_TXN_MODES})?"),
        ("COMMIT", r"(?:COMMIT|END)(?:\s+(?:WORK|TRANSACTION))?(?:\s+AND\s+(?P<no>NO\s+)?(?P<chain>CHAIN))?"),
        ("ROLLBACK", r"(?:ROLLBACK|ABORT)(?:\s+(?:WORK|TRANSACTION))?(?:\s+AND\s+(?P<no>NO\s+)?(?P<chain>CHAIN))?"),
        ("SAVEPOINT", rf"SAVEPOINT\s+{_SAVEPOINT_NAME}"),
        ("RELEASE", rf"RELEASE\s+(?:SAVEPOINT\s+)?{_SAVEPOINT_NAME}"),
        ("ROLLBACK", rf"ROLLBACK\s+(?:(?:WORK|TRANSACTION)\s+)?TO\s+(?P<to>(?:SAVEPOINT\s+)?{_SAVEPOINT_NAME})"),
    )
)
_SET_TRANSACTION_RE = re.compile(
    rf"SET\s+(?:(?:LOCAL\s+)?TRANSACTION|SESSION\s+CHARACTERISTICS\s+AS\s+TRANSACTION)\s+{_TXN_MODES}",
    re.IGNORECASE,
)


_TXN_SETTING_RE = re.compile(r"(?:default_)?transaction_(isolation|read_only|deferrable)")
_ISOLATION_LEVELS = frozenset({"serializable", "repeatable read", "read committed", "read uncommitted"})
# PostgreSQL's boolean spellings, with their unambiguous abbreviations.
_BOOLEAN_VALUE_RE = re.compile(r"on|off?|t(?:r(?:ue?)?)?|f(?:a(?:l(?:se?)?)?)?|y(?:es?)?|no?|1|0")


def _is_transaction_mode_setting(name: str, value: str) -> bool | None:
    """Whether *value* is valid for the transaction-mode setting *name*
    (``SET default_transaction_isolation TO ...``); ``None`` for another setting."""
    match = _TXN_SETTING_RE.fullmatch(name)
    if match is None:
        return None
    if value == "default":
        return True
    if match[1] == "isolation":
        return value in _ISOLATION_LEVELS
    return _BOOLEAN_VALUE_RE.fullmatch(value) is not None


def _transaction_command(sql: str) -> tuple[str, dict[str, str | None]] | None:
    """The CommandComplete tag and clauses of a transaction-control statement.

    The one place that recognises them, in every form PostgreSQL accepts
    (Bug-6592 F4, Bug-19756); ``None`` for any other statement.
    """
    statement = _strip_one_terminator(sql or "")
    for tag, pattern in _TXN_COMMANDS:
        match = pattern.fullmatch(statement)
        if match is not None:
            return tag, match.groupdict()
    return None


def _is_side_effecting_housekeeping(sql: str) -> bool:
    """True for driver-housekeeping commands whose ``_execute_for_extended``
    handling MUTATES connection state (Bug-6592 F4).

    ``SET``/``SET LOCAL`` capture a session var, ``COMMIT``/``ROLLBACK`` clear
    LOCAL scope and close the explicit transaction, ``DISCARD``/``RESET`` clear
    session state, ``BEGIN`` opens the explicit transaction. A portal Describe
    must be metadata-only, so it must NOT run these through the side-effecting
    execution helper — it returns NoData for them and lets the later Execute
    perform the actual command. ``SHOW`` and real SELECTs are side-effect free
    and are deliberately excluded.
    """
    u = _strip_one_terminator(sql).upper()
    return (
        u.startswith("SET ")
        or _transaction_command(sql) is not None
        or u.startswith("DEALLOCATE")
        or u.startswith("DISCARD")
        or u.startswith("RESET ")
        or u == "RESET"
    )


# ---------------------------------------------------------------------------
# Bug-10535: lazy catalogue — which statements need which metadata
# ---------------------------------------------------------------------------

class _MetadataRefused(Exception):
    """The lazily loaded catalogue failed; a FATAL ErrorResponse was sent."""


class _MetadataIncomplete(Exception):
    """Bug-10583: a column listing named a relation whose columns did not load.

    The statement is refused with a retryable error instead of answering with
    an empty column set that a BI tool would cache as the relation's schema.
    """

    def __init__(self, message: str, sqlstate: str = "57014") -> None:
        # 57014 query_canceled: the per-relation metadata timeout.
        super().__init__(message)
        self.sqlstate = sqlstate


# FROM-less functions whose answer reads relation metadata.
_RELATION_METADATA_FN_RE = re.compile(
    r"\b(?:obj_description|col_description|to_regclass|pg_table_is_visible)\s*\("
    r"|::\s*regclass\b",
    re.IGNORECASE,
)
_SQL_STRING_LITERAL_RE = re.compile(r"'(?:[^']|'')*'")
_CATALOGUE_OBJECT_RE = re.compile(
    r'\b(pg_[a-z_]+)\b(?!"?\s*\()'
    r'|\binformation_schema"?\s*\.\s*"?(\w+)'
    r'|\binfo"?\s*\.\s*"?(\w+)',
    re.IGNORECASE,
)
# Catalogue objects whose rows do not depend on any relation's columns: a
# statement that reads only these (a schema or table listing) is answered
# without building a single field surface.
_COLUMNLESS_CATALOGUE_OBJECTS = frozenset({
    "pg_catalog", "pg_namespace", "pg_class", "pg_tables", "pg_views",
    "pg_matviews", "pg_database", "pg_settings", "pg_type", "pg_proc",
    "pg_roles", "pg_user", "pg_tablespace", "pg_am", "pg_extension",
    "pg_inherits", "pg_enum", "pg_range", "pg_collation", "pg_language",
    "pg_description", "pg_shdescription", "pg_foreign_table",
    "pg_foreign_server", "pg_foreign_data_wrapper", "pg_event_trigger",
    "pg_auth_members", "pg_get_keywords",
    # Bug-10543 (owner DBeaver session 2026-09-30): rows that never depend on a
    # relation's columns. DBeaver's triggers / rules / policies / statistics
    # views read these; treating them as column listings built every field
    # surface (~60 s) and DBeaver gave up.
    "pg_trigger", "pg_rewrite", "pg_rules", "pg_policy", "pg_policies",
    "pg_sequence", "pg_sequences", "pg_partitioned_table", "pg_statistic_ext",
    "pg_publication", "pg_publication_rel", "pg_publication_tables",
    "pg_subscription", "pg_locks", "pg_stat_activity", "pg_stat_all_tables",
    "pg_stat_user_tables", "pg_statio_user_tables", "pg_depend",
    # Freshness and lineage rows require the governed relation columns;
    # owners, schema names and table names do not.
    "tables", "schemata", "views", "model_owners",
    # Power BI (Npgsql) start-up asks for the character sets; treating it as
    # a column listing built every field surface (~44 s, owner test
    # 2026-10-01) before Power BI could continue.
    "character_sets", "collations", "collation_character_set_applicability",
})
# A catalogue statement restricted to composite types (relkind 'c') reads no
# model relation's columns (Bug-10543, Power BI / Npgsql start-up).
_COMPOSITE_TYPES_ONLY_RE = re.compile(r"""\brelkind"?\s*=\s*'c'""", re.IGNORECASE)
# Predicates that narrow a column listing to named relations.
_REL_NAME_PRED_RE = re.compile(
    r"""\b(?:relname|table_name|tablename)"?\s*(=|I?LIKE)\s*E?'((?:[^']|'')*)'""",
    re.IGNORECASE,
)
_REL_NAME_IN_RE = re.compile(
    r"""\b(?:relname|table_name|tablename)"?\s+IN\s*\(([^)]*)\)""",
    re.IGNORECASE,
)
_REL_OID_PRED_RE = re.compile(
    r"""\b(?:oid|attrelid|indrelid|conrelid|confrelid|objoid|adrelid|objid|refobjid|tgrelid|ev_class|polrelid|inhrelid|inhparent|starelid|indexrelid|typrelid)"?\s*=\s*(\d+)\b""",
    re.IGNORECASE,
)
_REL_OID_IN_RE = re.compile(
    r"""\b(?:oid|attrelid|indrelid|conrelid|confrelid|objoid|adrelid|objid|refobjid|tgrelid|ev_class|polrelid|inhrelid|inhparent|starelid|indexrelid|typrelid)"?\s+IN\s*\(([\d\s,]+)\)""",
    re.IGNORECASE,
)
_REGCLASS_LITERAL_RE = re.compile(r"'((?:[^']|'')*)'\s*::\s*regclass", re.IGNORECASE)


def _statement_needs_metadata(sql: str) -> bool:
    """True when answering *sql* needs the connection's relation list.

    Driver start-up statements (``SET``, ``SHOW``, ``BEGIN``, ``SELECT 1``,
    ``SELECT version()``) reference no relation, so they never wait for the
    catalogue. Anything unparseable is treated as needing it (conservative).
    """
    stripped = _strip_one_terminator(sql)
    if not stripped:
        return False
    if re.match(r'^SHOW\s+"?max_identifier_length"?$', stripped, re.IGNORECASE):
        return True
    if re.search(r"\bcurrent_setting\s*\(\s*'max_identifier_length'", stripped, re.IGNORECASE):
        return True
    if _is_side_effecting_housekeeping(stripped) or stripped.upper().startswith("SHOW "):
        return False
    if _RELATION_METADATA_FN_RE.search(stripped):
        return True
    try:
        statements = sqlglot.parse(stripped, read="postgres")
    except Exception:
        return True
    if not statements or any(statement is None for statement in statements):
        return True
    return any(
        next(statement.find_all(exp.Table), None) is not None
        for statement in statements
    )


def _statement_needs_derived_relations(sql: str) -> bool:
    """True unless *sql* only reads model relations, not ``$KPIs`` or ``@`` ones.

    A catalogue statement lists every relation, so it needs them all. Anything
    that is not plainly a model question is treated as needing them. A Named
    Query relation always starts with ``@``, quoted or not, so a statement
    without that character names none.
    """
    if "@" in sql:
        return True
    try:
        statements = sqlglot.parse(_strip_one_terminator(sql), read="postgres")
    except Exception:
        return True
    names = [
        table.name.lower()
        for statement in statements if statement is not None
        for table in statement.find_all(exp.Table)
    ]
    return (
        not names
        or any(not name or name.endswith("$kpis") for name in names)
        or CatalogueDB.references_catalogue(sql)
    )


def _reads_relation_columns(sql: str) -> bool:
    """True when a catalogue statement reads column-level catalogue rows."""
    code = _SQL_STRING_LITERAL_RE.sub("''", sql)
    if re.search(r"\bcol_description\s*\(", code, re.IGNORECASE):
        return True
    for match in _CATALOGUE_OBJECT_RE.finditer(code):
        name = next(group for group in match.groups() if group).lower()
        if name not in _COLUMNLESS_CATALOGUE_OBJECTS:
            return True
    return False


def _like_pattern_regex(pattern: str, operator: str) -> re.Pattern:
    """Compile a SQL ``=`` / ``LIKE`` literal into a case-insensitive regex."""
    value = pattern.replace("''", "'")
    if operator == "=":
        return re.compile(re.escape(value) + r"\Z", re.IGNORECASE)
    out: list[str] = []
    escaped = False
    for char in value:
        if escaped:
            out.append(re.escape(char))
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "%":
            out.append(".*")
        elif char == "_":
            out.append(".")
        else:
            out.append(re.escape(char))
    return re.compile("".join(out) + r"\Z", re.IGNORECASE | re.DOTALL)


def _column_listing_targets(
    sql: str, oid_to_relation,
) -> tuple[list[re.Pattern], set[str]] | None:
    """Relation-name patterns and relations a column listing is narrowed to.

    ``None`` means the statement names no relation (an unfiltered listing).
    Literals naming catalogue objects (``dc.relname = 'pg_class'`` in pgjdbc's
    getColumns) are not relation filters.
    """
    patterns: list[re.Pattern] = []
    relations: set[str] = set()

    def _is_catalogue_name(value: str) -> bool:
        lowered = value.lower()
        return lowered.startswith("pg_") or lowered in _COLUMNLESS_CATALOGUE_OBJECTS

    for operator, literal in _REL_NAME_PRED_RE.findall(sql):
        if not _is_catalogue_name(literal):
            patterns.append(_like_pattern_regex(literal, operator.upper()))
    for items in _REL_NAME_IN_RE.findall(sql):
        for literal in _SQL_STRING_LITERAL_RE.findall(items):
            value = literal[1:-1]
            if not _is_catalogue_name(value):
                patterns.append(_like_pattern_regex(value, "="))
    for literal in _REGCLASS_LITERAL_RE.findall(sql):
        value = literal.replace("''", "'").split(".")[-1].strip('"')
        if not _is_catalogue_name(value):
            patterns.append(_like_pattern_regex(value, "="))
    oids = [int(oid) for oid in _REL_OID_PRED_RE.findall(sql)]
    for items in _REL_OID_IN_RE.findall(sql):
        oids.extend(int(part) for part in items.replace(",", " ").split())
    for oid in oids:
        relation = oid_to_relation(oid)
        if relation is not None:
            relations.add(relation)
    if not patterns and not relations:
        return None
    return patterns, relations


def _unpack_metadata(metadata: tuple) -> tuple:
    """``fetch_model_metadata``'s 12 maps plus the deferred-column loaders.

    The 13th element exists only for a ``defer_field_surfaces`` fetch.
    """
    if len(metadata) == 12:
        return (*metadata, {})
    return tuple(metadata)


# ---------------------------------------------------------------------------
# sqlglot-based SQL helpers (primary path; regex is the fallback)
# ---------------------------------------------------------------------------

_TABLE_NAME_REGEX = re.compile(
    r'(?:from|join)\s+'
    r'(?:(?:"[^"]+"|\w+)\.)?'
    r'(@?"(?:[^"]|"")+"|@?\w+)',
    re.IGNORECASE,
)


def _parse_database_param(
    raw_db: str,
) -> tuple[str, str | None, str | None, str | None] | None:
    """Parse the startup ``database`` param (Bug-5878).

    Accepted forms: ``<tenant>``, ``<tenant>/<model>``,
    ``<tenant>/<project>/<model>`` and ``<tenant>/<project>/<model>/<persona>``.
    Returns ``(tenant_slug, project_hint, model_hint, persona_hint)``, or
    ``None`` when the value is malformed (empty segment or more than four
    parts) so the caller can reject it with a clear message.
    """
    if "/" not in raw_db:
        return raw_db, None, None, None
    parts = raw_db.split("/")
    if len(parts) > 4 or not all(parts):
        return None
    if len(parts) == 2:
        return parts[0], None, parts[1], None
    return parts[0], parts[1], parts[2], parts[3] if len(parts) == 4 else None


def _projection_alias_map(
    sql: str,
) -> tuple[dict[str, str], list[tuple[str | None, str]] | None]:
    """Return legacy aliases and ordered (source, output) for each SELECT item.

    *source* is the catalogue column name for a bare or aliased column, or
    ``None`` for a computed projection (aggregate, function, CASE, ...). A
    star or unnameable item returns ``projections is None`` so the caller
    keeps the name-based fallback. Mixed column + aggregate lists still
    return a full positional list (Bug-10821); the pre-fix path dropped
    those shapes and the source-name alias map then kept only the last
    alias of a repeated dimension.
    """
    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
    except Exception:
        return {}, None
    if not isinstance(parsed, exp.Select):
        return {}, None
    aliases: dict[str, str] = {}
    projections: list[tuple[str | None, str]] = []
    has_star = False
    for proj in parsed.expressions:
        if isinstance(proj, exp.Alias) and isinstance(proj.this, exp.Column):
            source = proj.this.name
            output = proj.alias
            if not source or not output:
                return aliases, None
            if source != output:
                aliases[source.lower()] = output
        elif isinstance(proj, exp.Column) and not isinstance(proj.this, exp.Star):
            source = proj.name
            output = source
        elif isinstance(proj, exp.Star) or (isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star)):
            # A wildcard's expanded arity is not known at this seam.
            has_star = True
            continue
        else:
            # A scalar output still occupies one SELECT position. Its name is
            # owned by the same PostgreSQL projection rule used by Describe.
            projections.append((None, _computed_projection_output_name(proj, sql)))
            continue
        if source and output:
            projections.append((source, output))
        else:
            has_star = True
    return aliases, projections if not has_star else None


# PostgreSQL's own name for an unaliased projection it cannot name after a
# column or a function — e.g. ``SELECT a + b FROM t`` describes as ``?column?``.
_PG_UNNAMED_PROJECTION = "?column?"


def _projection_has_star(sql: str) -> bool:
    """True when *sql*'s SELECT list contains a ``*`` (Bug-9116).

    Marks the describes that ENUMERATE a field list rather than confirming
    columns the client already named — the ones that must revalidate CLS first.
    Unparseable SQL answers True: the conservative side is to revalidate.
    """
    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
    except Exception:
        return True
    if not isinstance(parsed, exp.Select):
        return False
    return any(
        isinstance(proj, exp.Star)
        or (isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star))
        for proj in parsed.expressions
    )


def _computed_projection_output_name(proj: exp.Expression, sql: str) -> str:
    """PostgreSQL's output column name for a computed projection (Bug-9433).

    The gateway presents a PostgreSQL wire interface, so it names an unaliased
    expression the way PostgreSQL does: an explicit alias wins; otherwise a
    function call is named after the function (``COUNT(*)`` -> ``count``,
    ``SUM(x)`` -> ``sum``), a cast after the column or function it converts, a
    CASE after its ELSE, a scalar subquery after its column, and anything else
    falls back to ``?column?``. ``figure_name`` owns that rule for every
    statement of the gateway (Bug-19655). FILTER, OVER, WITHIN GROUP and
    brackets do not change the name (Bug-19648).

    The function name is the one written in *sql*, the text *proj* was parsed
    from, not the parser's own name for the call (Bug-19652).

    This is deliberately NOT an attempt to predict what the SOURCE will call the
    column — that is dialect-dependent (PostgreSQL says ``count``, BigQuery says
    ``f0_``) and unknowable before execution. It is the name the GATEWAY commits
    to, in Describe and in the served RowDescription alike, so the client sees
    one stable PostgreSQL-shaped answer on either connector.
    """
    if isinstance(proj, exp.Alias):
        return proj.alias or _PG_UNNAMED_PROJECTION
    return figure_name(proj, lambda call: _written_call_name(call, sql))


def _written_call_name(proj: exp.Expression, sql: str) -> str | None:
    """The name of a function call as *sql* spells it; None for no call."""
    end = proj.meta.get("end")
    if end is not None and sql[end + 1:].lstrip().startswith("("):
        written = sql[proj.meta["start"]:end + 1]
        if written.startswith('"'):
            return written[1:-1].replace('""', '"')
        return written.lower()
    if isinstance(proj, exp.Trim):
        return {"LEADING": "ltrim", "TRAILING": "rtrim"}.get(proj.text("position").upper(), "btrim")
    if isinstance(proj, exp.Extract):
        # EXTRACT(year FROM d) and date_part('year', d) parse to one node
        # without a position. Its place among those calls finds the word.
        tokens = sqlglot.tokenize(sql, read="postgres")
        words = [token.text.lower() for token, following in zip(tokens, tokens[1:])
                 if following.text == "(" and token.text.lower() in {"extract", "date_part"}]
        calls = [id(call) for call in proj.root().find_all(exp.Extract, bfs=False)]
        return words[calls.index(id(proj))] if len(words) == len(calls) else "extract"
    if not isinstance(proj, exp.Func):
        return None
    # The parser keeps no position for some calls; its PostgreSQL text has the name.
    rendered = proj.sql(dialect="postgres").partition("(")[0]
    return (rendered if rendered.isidentifier() else proj.sql_name()).lower()


def _apply_projection_aliases(
    sql: str, columns_meta: list, rows_data: list
) -> tuple[list, list]:
    """Restore direct column aliases in JDBC output metadata and dict rows."""
    aliases, projections = _projection_alias_map(sql)
    if projections is not None and len(projections) == len(columns_meta):
        source_names: list[str] = []
        for col in columns_meta:
            name = col.get("name") if isinstance(col, dict) else col
            if name is None:
                source_names = []
                break
            source_names.append(str(name))

        # Computed labels belong to the source until result conformance names
        # them for PostgreSQL. Keep their real labels here, including any that
        # reserve a suffix the executor must skip for a direct-column repeat.
        projection_outputs = [
            output if source is not None else name
            for name, (source, output) in zip(source_names, projections)
        ]
        if len(source_names) == len(projections) and all(
            name.lower() == output.lower()
            for name, output in zip(source_names, projection_outputs)
        ):
            # Some router paths retain projection aliases. Their result names
            # and dictionary keys already match the original ordered SELECT.
            return columns_meta, rows_data

        # The router sees the normalized query and returns source names. The
        # PostgreSQL executor disambiguates duplicate names positionally, e.g.
        # ``amount, amount`` becomes ``amount, amount_1``. Use that owner's
        # inverse convention to confirm the result still corresponds to this
        # ordered direct-column occurrences, then restore aliases by occurrence.
        # Scalar outputs keep their own positions and Describe's naming rule.
        from shared.result_column_names import disambiguate_column_names

        # Bug-11584: rename this projection's own names forward with the
        # executor's rule and compare position by position. Guessing the
        # originals back from the result names cannot tell a real ``x_1``
        # from a repeat of ``x``. A computed item carries its source label.
        # Each position may carry its own alias, its unrenamed name, or the
        # executor's rename of it; never another position's name.
        requested = [
            source if source is not None else name
            for name, (source, _output) in zip(source_names, projections)
        ]
        renamed = disambiguate_column_names(requested)
        # Forwarded SQL retains client aliases. Apply the same executor policy
        # to those output labels too, reserving genuine suffixed labels.
        renamed_outputs = disambiguate_column_names(projection_outputs)
        if len(source_names) == len(projections) and all(
            projections[i][0] is None or name.lower() in {
                renamed[i].lower(), requested[i].lower(),
                projection_outputs[i].lower(), renamed_outputs[i].lower(),
            }
            for i, name in enumerate(source_names)
        ):
            repeated_outputs = len({name.lower() for name in projection_outputs}) < len(
                projection_outputs
            )
            if (
                not repeated_outputs
                and all(
                    source is not None and source == output
                    for source, output in projections
                )
            ):
                return columns_meta, rows_data

            positional_rows = rows_data
            if repeated_outputs:
                # A dict cannot represent two occurrences with the same output
                # name. Preserve the executor's original values by projection
                # position before relabeling metadata. The executor owns the
                # source-name disambiguation above; this conversion does not
                # infer duplicate suffixes.
                positional_rows = [
                    [row.get(source_name) for source_name in source_names]
                    if isinstance(row, dict) else row
                    for row in rows_data
                ]

            aliased_columns: list = []
            for col, output in zip(columns_meta, projection_outputs):
                if isinstance(col, dict):
                    updated = dict(col)
                    updated["name"] = output
                    aliased_columns.append(updated)
                else:
                    aliased_columns.append(output)

            if repeated_outputs:
                return aliased_columns, positional_rows

            row_outputs = [
                (source_name, output)
                for source_name, output in zip(source_names, projection_outputs)
            ]
            output_names = {output for _source, output in row_outputs}
            aliased_rows: list = []
            for row in rows_data:
                if not isinstance(row, dict):
                    aliased_rows.append(row)
                    continue
                updated = dict(row)
                for source_name in set(source_names):
                    if source_name not in output_names:
                        updated.pop(source_name, None)
                for source_name, output in row_outputs:
                    if source_name in row:
                        updated[output] = row[source_name]
                aliased_rows.append(updated)
            return aliased_columns, aliased_rows

    if not aliases:
        return columns_meta, rows_data

    source_to_alias: dict[str, str] = {}
    aliased_columns: list = []
    for col in columns_meta:
        if isinstance(col, dict):
            name = col.get("name")
            alias = aliases.get(str(name).lower()) if name is not None else None
            if alias:
                updated = dict(col)
                updated["name"] = alias
                aliased_columns.append(updated)
                source_to_alias[str(name)] = alias
            else:
                aliased_columns.append(col)
            continue
        name = str(col)
        alias = aliases.get(name.lower())
        if alias:
            aliased_columns.append(alias)
            source_to_alias[name] = alias
        else:
            aliased_columns.append(col)

    if not source_to_alias:
        return columns_meta, rows_data

    aliased_rows: list = []
    for row in rows_data:
        if not isinstance(row, dict):
            aliased_rows.append(row)
            continue
        # Bug-10295: read every value from the original row. Renaming in place
        # lost a value when aliases swap names (a AS b, b AS a).
        updated = {k: v for k, v in row.items() if k not in source_to_alias}
        for source, alias in source_to_alias.items():
            if source in row:
                updated[alias] = row[source]
        aliased_rows.append(updated)
    return aliased_columns, aliased_rows


def _is_constant_select_sqlglot(sql: str) -> bool:
    """Check whether a scalar statement has no external table references.

    A name that a ``WITH`` query of the statement defines is not external.
    """
    try:
        parsed = sqlglot.parse(sql, read="postgres")
        if not parsed or not isinstance(parsed[0], (exp.Select, exp.Values, exp.SetOperation)):
            return False
        tables = list(parsed[0].find_all(exp.Table))
        if not tables or parsed[0].find(exp.With) is None:
            return not tables
        local = {
            id(table) for scope in traverse_scope(parsed[0]) for table in scope.tables
            if isinstance(scope.sources.get(table.alias_or_name), Scope)
        }
        return all(id(table) in local for table in tables)
    except Exception:
        return False




class PGWireServer:
    """
    Asyncio-based PostgreSQL wire protocol handler.

    One instance per accepted TCP connection.
    """

    def __init__(self) -> None:
        # Bug-10543 option A: background build of this connection's deferred
        # relation columns (see _start_column_warmup).
        self._column_warmup: asyncio.Task | None = None
        self._metadata_idle = asyncio.Event()
        self._metadata_idle.set()
        global _conn_counter
        # M-06 fix: atomic increment with lock to prevent duplicate PIDs
        with _conn_counter_lock:
            _conn_counter += 1
            self._pid = _conn_counter
        self._tenant_slug: str = ""
        self._model_id: Optional[str] = None
        # The persona named in the database name, and its id once resolved.
        self._persona_hint: Optional[str] = None
        self._startup_model_hint = ""
        self._persona_id: Optional[str] = None
        self._jwt_token: str = ""
        self._model_names: list[str] = []
        self._table_columns: dict[str, list[dict]] = {}
        self._table_model_id: dict[str, str] = {}  # table_name → model_id
        self._table_descriptions: dict[str, str] = {}  # table_name → model.description
        self._table_trust_meta: dict[str, dict] = {}  # table_name → freshness/source/owner
        self._table_persona_id: dict[str, Optional[str]] = {}  # table_name → persona_id | None
        self._table_include_hidden: dict[str, bool] = {}  # table_name → includes_hidden_columns
        self._table_query_name: dict[str, str] = {}  # exposed relation → canonical model slug
        self._table_foreign_keys: dict[str, list[dict[str, str]]] = {}
        self._table_row_estimates: dict[str, int | float | None] = {}
        self._looker_relations: set[str] = set()
        self._table_project_slug: dict[str, str] = {}  # table_name → project_slug
        # Bug-10130: CLS revalidation state. The fingerprint records the persona
        # state the CURRENT catalogue was built from, so the refresh can skip the
        # metadata fan-out when nothing CLS-relevant changed. None means "no
        # baseline yet", which forces the full refresh (fail-closed).
        self._catalogue_cls_fingerprint: tuple[str, ...] | None = None
        self._catalogue_metadata_revision: tuple[str, ...] | None = None
        self._cls_project_id: str = ""  # resolved once, reused per validation
        self._statements: dict[str, str] = {}  # statement_name → raw SQL (with $N placeholders)
        self._statement_param_oids: dict[str, list[int]] = {}  # statement_name → declared or inferred param OIDs
        self._statement_declared_param_oids: dict[str, list[int]] = {}
        self._statement_result_oids: dict[str, tuple[int, ...]] = {}
        # The open portals of the query loop (portal name → state).
        self._portals: dict[str, dict] = {}
        self._session_vars: dict[str, str] = {}  # app.<name> → value (for parameterized filters)
        # Bug-6592: SET LOCAL app.* is transaction-scoped and must NOT share
        # _session_vars' connection lifetime. Captured here separately and
        # cleared at transaction end (COMMIT/ROLLBACK) and on the full-reset
        # commands (DISCARD/RESET), never on BEGIN/SAVEPOINT.
        self._session_vars_local: dict[str, str] = {}  # app.<name> → value (SET LOCAL only)
        # Bug-6592 F4: is an EXPLICIT transaction block open (client issued
        # BEGIN and has not yet COMMIT/ROLLBACK)? SET LOCAL scope ends at the
        # transaction boundary: an implicit transaction ends at each Sync, an
        # explicit one spans Syncs until COMMIT/ROLLBACK. This flag is what
        # tells the Sync handler which case it is in.
        self._in_explicit_txn: bool = False
        self._catalogue: CatalogueDB | None = None
        self._catalogue_built_at: float = 0.0  # monotonic timestamp of last catalogue build
        # Bug-10586: the authenticated user's login name (the verified JWT
        # subject); what current_user / session_user report.
        self._session_user: str = ""
        # Bug-8187: monotonic time of the first CLS refresh failure in the
        # current run of failures; None once a refresh succeeds.
        self._catalogue_refresh_failed_since: float | None = None
        # Bug-10535: the catalogue is loaded lazily after ReadyForQuery. The
        # relation list loads on the first statement that needs it; each
        # model-persona relation's columns load on the first statement that
        # reads them (``_deferred_columns`` holds the not-yet-loaded ones).
        self._lazy_catalogue: bool = False
        self._metadata_pending: bool = False
        # False while the listing in use leaves the ``$KPIs`` relations out,
        # because no statement of this session has needed them yet.
        self._derived_relations_listed: bool = True
        self._deferred_columns: dict[str, router_client.DeferredRelationColumns] = {}
        # Why the last load of a deferred relation was refused, if it was.
        self._column_refusals: dict[str, str] = {}
        self._catalogue_looker_enabled: bool = settings.LOOKER_GATEWAY_ENABLED
        self._tls_active = False
        self._jdbc_port = settings.JDBC_PORT
        self._startup_application_name = ""
        self._application_name = ""
        self._peer_ip: str = "unknown"  # F-001-07: per-IP governance key
        self._client_kind: str | None = None
        # F-001-12: a real per-connection cancel key so the advertised
        # BackendKeyData is not a misleading all-zero secret.
        self._cancel_secret = int.from_bytes(os.urandom(4), "big")

    async def handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        local = writer.get_extra_info("sockname")
        if isinstance(local, tuple) and len(local) >= 2:
            self._jdbc_port = local[1]
        # F-001-07: peer IP drives the per-IP connection cap / auth throttle.
        self._peer_ip = peer[0] if isinstance(peer, (tuple, list)) and peer else "unknown"
        logger.info("New JDBC connection from %s (pid=%d)", peer, self._pid)

        try:
            await self._run(reader, writer)
        except asyncio.IncompleteReadError:
            pass  # client disconnected cleanly
        except SessionRevokedError as exc:
            # G2 / grok F-001-01: the query path already reported 28000 to the
            # client; the raise reaches here so the finally closes the socket.
            # This is an expected fail-closed path, not a handler error.
            logger.info(
                "JDBC connection closed after session rejection (pid=%d): %s",
                self._pid, exc,
            )
        except SessionAuthorityUnavailableError as exc:
            logger.info(
                "JDBC connection closed while session authority was unavailable "
                "(pid=%d): %s",
                self._pid,
                exc,
            )
        except proto.FrameTooLargeError as exc:
            logger.warning("JDBC oversize frame from %s (pid=%d): %s", peer, self._pid, exc)
        except Exception as exc:
            logger.error("JDBC handler error (pid=%d): %s", self._pid, exc)
        finally:
            if self._column_warmup is not None:
                self._column_warmup.cancel()
            if self._catalogue is not None:
                self._catalogue.close()
            writer.close()
            logger.info("JDBC connection closed (pid=%d)", self._pid)

    # ------------------------------------------------------------------
    # Startup handshake
    # ------------------------------------------------------------------

    async def _resolve_startup_model_hint(self) -> bool:
        """Resolve the model name, reading a fresh listing before refusing it.

        The burst-cached listing may be older than a model that was just
        published or created again, so it never decides that a name is unknown.
        """
        self._startup_model_hint = str(self._model_id or "")
        return await self._resolve_model_hint() or await self._resolve_model_hint(fresh=True)

    async def _resolve_model_hint(self, *, fresh: bool = False) -> bool:
        """Validate and normalize a named model before ReadyForQuery.

        A full JDBC catalogue can require several protocol metadata families
        and persona-specific Named Query checks. The startup contract needs
        only enough information to reject an invalid model/project hint with
        SQLSTATE 3D000. Keeping that cheap check before ReadyForQuery preserves
        the useful connection error while the full catalogue loads after the
        client's connection timer has stopped.
        """
        if not self._model_id:
            return True
        try:
            models = await list_all_models_for_tenant(
                self._tenant_slug,
                self._jwt_token,
                **({"use_cache": False} if fresh else {}),
            )
        except ModelMetadataUnavailable:
            raise
        except Exception as exc:
            raise ModelMetadataUnavailable(
                f"Model listing for tenant {self._tenant_slug!r} is unavailable: {exc}"
            ) from exc

        project_hint = str(getattr(self, "_project_hint", "") or "").lower()
        failed_projects = getattr(models, "failed_projects", ())
        if listing_incomplete_for_project(
            failed_projects, project_hint or None,
        ):
            raise ModelMetadataUnavailable(
                f"Model listing for tenant {self._tenant_slug!r} is incomplete "
                f"({len(failed_projects)} "
                f"project(s) could not be listed)."
            )
        scoped = [
            model for model in models
            if not project_hint
            or str(model.get("project_slug") or "").lower() == project_hint
        ]
        hint = str(self._model_id)
        exact_id = [model for model in scoped if str(model.get("id")) == hint]
        matches = exact_id or [
            model for model in scoped
            if str(model.get("slug") or "").lower() == hint.lower()
            or str(model.get("name") or "").lower() == hint.lower()
        ]
        if not matches:
            return False

        resolved_ids = {
            str(model["id"])
            for model in matches
            if model.get("id") is not None
        }
        if len(resolved_ids) == 1:
            self._model_id = next(iter(resolved_ids))
            served_model = next(
                model for model in matches if str(model.get("id")) == self._model_id
            )
            self._cls_project_id = str(served_model.get("project_id") or "")
            self._served_project_slug = str(served_model.get("project_slug") or "")
        return True

    async def _follow_recreated_model(self) -> bool:
        """Move to the model that now has the connection's model name, if any.

        A model deleted and created again keeps its name and has a new id, and
        the name may have been resolved from a listing older than that.
        """
        listed_id, hint = self._model_id, self._startup_model_hint
        if not hint or hint == listed_id:
            return False
        self._model_id = hint
        if (
            await self._resolve_model_hint(fresh=True)
            and self._model_id != listed_id
            and await self._resolve_startup_persona_hint()
        ):
            return True
        self._model_id = listed_id
        return False

    async def _resolve_startup_persona_hint(self) -> bool:
        """Bind the connection to the persona named in the database name.

        The model service lists only the personas this user may use, so an
        unknown persona and one the user does not hold give the same answer.
        """
        if not self._persona_hint:
            return True
        if not self._cls_project_id:
            return False
        try:
            personas = await router_client.get_model_personas(
                self._model_id, self._tenant_slug, self._jwt_token,
                project_id=self._cls_project_id, require_available=True,
            )
        except Exception as exc:
            raise ModelMetadataUnavailable(
                f"Persona listing for model {self._model_id} is unavailable: {exc}"
            ) from exc
        hint = self._persona_hint.lower()
        self._persona_id = next(
            (str(p["id"]) for p in personas
             if p.get("id") and str(p.get("slug") or "").lower() == hint),
            None,
        )
        return self._persona_id is not None

    # ------------------------------------------------------------------
    # Bug-10535: lazy catalogue
    # ------------------------------------------------------------------

    def _catalogue_settings(self) -> dict[str, str]:
        return {
            "ssl": "on" if self._tls_active else "off",
            "port": str(self._jdbc_port),
            "application_name": self._startup_application_name,
            "session_authorization": self._session_user or "tessallite",
        }

    def _configure_session_catalogue(self, catalogue: CatalogueDB) -> CatalogueDB:
        if self._application_name != self._startup_application_name:
            catalogue.set_application_name(self._application_name)
        return catalogue

    def _new_catalogue(self, looker_enabled: bool) -> CatalogueDB:
        return self._configure_session_catalogue(CatalogueDB(
            model_names=self._model_names,
            table_columns=self._table_columns,
            table_descriptions=self._table_descriptions,
            table_trust_meta=self._table_trust_meta,
            table_model_id=self._table_model_id,
            table_foreign_keys=self._table_foreign_keys,
            table_row_estimates=self._table_row_estimates,
            looker_enabled=looker_enabled,
            looker_relations=self._looker_relations,
            tenant_slug=self._tenant_slug,
            table_project_slug=self._table_project_slug,
            session_user=self._session_user,
            session_settings=self._catalogue_settings(),
        ))

    async def _load_metadata(
        self, writer: asyncio.StreamWriter, *, derived_relations: bool = True,
    ) -> bool:
        """Load the relation list (not the columns) of this connection.

        Without *derived_relations* the ``$KPIs`` and ``@`` Named Query relations
        are left out: naming them binds every KPI and definition, which a model
        question never uses.

        An unknown named model returns ``False`` after a FATAL ErrorResponse.
        A metadata outage raises ``_MetadataIncomplete`` so the session can retry.
        """
        # If no model_id was given, all enabled models for the tenant are
        # listed so DBeaver can browse tables without specifying a model.
        try:
            metadata = await fetch_model_metadata(
                self._model_id,
                self._tenant_slug,
                self._jwt_token,
                project_slug=getattr(self, "_project_hint", None) or getattr(
                    self, "_served_project_slug", None,
                ),
                project_id=self._cls_project_id or None,
                # Bug-9061: the connection-setup fan-out is burst-cached. The
                # CLS revalidation path deliberately does NOT pass this.
                use_cache=True,
                defer_field_surfaces=True,
                **({} if derived_relations else {"defer_derived_relations": True}),
                **({"persona_id": self._persona_id} if self._persona_id else {}),
            )
        except ModelAccessRefused as exc:
            raise _MetadataIncomplete(str(exc), _ROUTER_STATUS_SQLSTATE[403]) from exc
        except ModelMetadataUnavailable as exc:
            logger.warning("JDBC catalogue listing unavailable (pid=%d): %s", self._pid, exc)
            raise _MetadataIncomplete(
                "The table list is temporarily unavailable. Retry shortly.", "57P03",
            ) from exc
        (
            model_names,
            table_columns,
            self._table_model_id,
            self._table_descriptions,
            self._table_trust_meta,
            self._table_persona_id,
            self._table_include_hidden,
            self._table_query_name,
            self._table_foreign_keys,
            self._table_row_estimates,
            self._looker_relations,
            self._table_project_slug,
            deferred_columns,
        ) = _unpack_metadata(metadata)
        # The listing may be the shared burst-cache entry: copy the two maps
        # this connection fills in as relation columns load.
        self._model_names = list(model_names)
        self._table_columns = dict(table_columns)
        self._deferred_columns = dict(deferred_columns)
        self._start_column_warmup()
        logger.info(
            "Metadata loaded (pid=%d): tenant=%s model_id=%s tables=%s "
            "(columns deferred for %d relation(s))",
            self._pid, self._tenant_slug, self._model_id, self._model_names,
            len(self._deferred_columns),
        )
        # Bug-5878: a model (and optional project) hint that resolved to no
        # relations means the connection can never serve a query — fail now
        # with a clear message instead of "Cannot determine model" per query.
        if self._model_id and not self._model_names:
            try:
                recreated = await self._follow_recreated_model()
            except ModelMetadataUnavailable as exc:
                raise _MetadataIncomplete(
                    "The table list is temporarily unavailable. Retry shortly.", "57P03",
                ) from exc
            if recreated:
                return await self._load_metadata(writer, derived_relations=derived_relations)
            _scope = (
                f"project {self._project_hint!r}"
                if getattr(self, "_project_hint", None)
                else f"tenant {self._tenant_slug!r}"
            )
            writer.write(
                proto.error_response(
                    f"Unknown model {str(self._model_id)!r} in {_scope}. "
                    "Connect with dbname <tenant>, <tenant>/<model>, or "
                    "<tenant>/<project>/<model> using the model's slug.",
                    severity="FATAL",
                    code="3D000",
                )
            )
            await writer.drain()
            return False
        # Normalize a slug hint to the resolved model UUID so downstream
        # fallbacks (_resolve_model_id_for_sql) hand the router a real id.
        if self._model_id and self._table_model_id:
            _resolved_ids = set(self._table_model_id.values())
            if len(_resolved_ids) == 1 and str(self._model_id) not in _resolved_ids:
                self._model_id = next(iter(_resolved_ids))

        old_catalogue = self._catalogue
        self._catalogue_looker_enabled = settings.LOOKER_GATEWAY_ENABLED
        self._catalogue = self._new_catalogue(self._catalogue_looker_enabled)
        if old_catalogue is not None:
            old_catalogue.close()
        self._catalogue_built_at = time.monotonic()
        self._derived_relations_listed = derived_relations
        # The revalidation baseline belongs to the catalogue this one replaces.
        self._catalogue_cls_fingerprint = None
        self._catalogue_metadata_revision = None
        return True

    async def _ensure_metadata(
        self, sql: str, writer: asyncio.StreamWriter, *, describe_only: bool = False,
        validate: bool = False,
    ) -> None:
        """Load what *sql* needs before it runs (Bug-10535).

        The relation list loads on the first statement that references a
        relation or a catalogue relation table; the columns of a model-persona
        relation load when a statement reads them. Raises ``_MetadataRefused``
        after a FATAL ErrorResponse for an unknown requested model.
        """
        if not self._lazy_catalogue and not validate:
            return
        # Do not let prefetch start another relation while the statement
        # validates its revision and queues its own column requests.
        self._metadata_idle.clear()
        try:
            if self._metadata_pending:
                if not _statement_needs_metadata(sql):
                    return
                if not await self._run_cancellable_metadata(self._load_metadata(
                    writer, derived_relations=_statement_needs_derived_relations(sql),
                )):
                    raise _MetadataRefused()
                self._metadata_pending = False
            elif (
                not self._derived_relations_listed
                and _statement_needs_metadata(sql)
                and _statement_needs_derived_relations(sql)
            ):
                if not await self._run_cancellable_metadata(self._load_metadata(
                    writer, derived_relations=True,
                )):
                    raise _MetadataRefused()
            elif self._catalogue is not None and _statement_needs_metadata(sql) and (
                self._catalogue.references_catalogue(sql)
                or re.match(r"^SHOW\s+", _strip_one_terminator(sql), re.IGNORECASE)
                or (describe_only and (validate or _projection_has_star(sql)))
            ):
                # A CLS refresh re-lists the relations with their columns deferred
                # again; run it before loading columns, not after, or this
                # statement would read the freshly emptied column lists.
                if not await self._refresh_catalogue_if_stale():
                    self._refuse_unrefreshable_catalogue()
            await self._resolve_statement_columns(sql, describe_only=describe_only)
        finally:
            self._metadata_idle.set()

    async def _resolve_statement_columns(self, sql: str, *, describe_only: bool = False) -> None:
        """Resolve against the validated listing, including a portal Describe fallback."""
        if self._deferred_columns:
            if (
                describe_only
                and self._catalogue is not None
                and self._catalogue.references_catalogue(sql)
            ):
                # Bug-10543: a catalogue statement's result shape comes from
                # the catalogue layout, not from any relation's columns, and at
                # Describe its $n parameters are still unbound, so an OID
                # filter cannot be resolved and every relation would load.
                # Load at Execute, where the bound values name the relation.
                return
            targets = self._relations_needing_columns(sql)
            if targets:
                await self._run_cancellable_metadata(self._load_relation_columns(targets))
                self._refuse_incomplete_column_listing(sql, targets)

    def _refuse_unrefreshable_catalogue(self) -> None:
        """Refuse a catalogue whose current access policy cannot be established."""
        raise _MetadataIncomplete(
            "The table and column list cannot be checked against the current "
            "access policy right now; retry shortly.",
            sqlstate="57P03",
        )

    def _refuse_incomplete_column_listing(self, sql: str, targets: set[str]) -> None:
        """Refuse column metadata when any requested relation is still loading.

        Schema-wide listings need the same completeness as a named relation:
        publishing the ready subset changes the schema on the next request.
        """
        missing = sorted(targets & self._deferred_columns.keys())
        if not missing or self._catalogue is None:
            return
        if not self._catalogue.references_catalogue(sql) and not _projection_has_star(sql):
            return
        if all(name in self._column_refusals for name in missing):
            raise _MetadataIncomplete(
                self._column_refusals[missing[0]], _ROUTER_STATUS_SQLSTATE[403],
            )
        raise _MetadataIncomplete(
            "The column list of " + ", ".join(missing) + " is not available yet "
            "(its governed field surface did not load); retry the statement."
        )

    def _relations_needing_columns(self, sql: str) -> set[str]:
        """Deferred relations whose columns *sql* reads."""
        if not _statement_needs_metadata(sql):
            return set()
        deferred = self._deferred_columns
        if self._catalogue is not None and self._catalogue.references_catalogue(sql):
            if not _reads_relation_columns(sql):
                return set()  # schema / table listing: names only
            if _COMPOSITE_TYPES_ONLY_RE.search(sql):
                # Npgsql's start-up "field definitions for (free-standing)
                # composite types" (Power BI, 2026-09-30): relkind 'c' rows
                # are composite types, never a model relation, so no relation
                # columns are needed. Loading all of them held Power BI's
                # connection ~27 s and it reported the table as not usable in
                # DirectQuery.
                return set()
            targets = _column_listing_targets(sql, self._catalogue.relation_for_oid)
            if targets is None:
                return set(deferred)  # unfiltered column listing
            patterns, relations = targets
            return {
                name for name in deferred
                if name in relations or any(p.match(name) for p in patterns)
            }
        # A model query: the relations it reads (typing and Describe use them).
        table_names = self._extract_tables_via_sqlglot(sql) or self._extract_tables_via_regex(sql)
        needed: set[str] = set()
        for table_name in table_names:
            key = self._match_relation_key(table_name, self._table_model_id)
            if key is not None and key in deferred:
                needed.add(key)
        return needed

    def _start_column_warmup(self) -> None:
        """Build every deferred relation's governed columns in the background.

        Owner decision 2026-09-30 (Bug-10543, option A): a schema-wide request
        (DBeaver's Indexes view) needs every relation's columns, and building
        them cold took ~30 s. After the relation list loads, the builds start
        without blocking any statement. Each ``DeferredRelationColumns`` keeps
        its result and shares a build with concurrent callers, so a statement
        that needs the columns later gets them from that cache (or joins the
        build in flight). This task never swaps the connection's catalogue;
        the statement path does that, as before. Same governed calls, same
        user and persona; failures are left to the statement path to retry.
        Off with GATEWAY_JDBC_COLUMN_WARMUP=false.
        """
        if os.environ.get("GATEWAY_JDBC_COLUMN_WARMUP", "true").strip().lower() in (
            "0", "false", "no", "off",
        ):
            return
        loaders = list(self._deferred_columns.values())
        if not loaders:
            return
        if self._column_warmup is not None:
            self._column_warmup.cancel()
        async def _all() -> None:
            # Bug-11106: prefetch one surface at a time, leaving the governed
            # owner capacity for a statement's requested relation. A timed-out
            # wait does not stop DeferredRelationColumns' shielded build, so
            # releasing a semaphore then would accumulate unfinished builds.
            # Await the actual shared build; its governed HTTP timeout remains.
            # Foreground column requests keep their own deadline/concurrency.
            for loader in loaders:
                await self._metadata_idle.wait()
                try:
                    await loader.load()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - the statement path retries
                    pass

        self._column_warmup = asyncio.ensure_future(_all())
        self._column_warmup.add_done_callback(
            lambda task: task.cancelled() or task.exception()
        )

    async def _load_relation_columns(self, names: set[str]) -> None:
        """Build the columns of *names* concurrently, then rebuild the catalogue.

        Each relation is bounded by the per-relation timeout; a slow or failing
        one is logged and skipped (it keeps no columns and is retried by the
        next statement that reads it) instead of blocking the others.
        """
        timeout = router_client.metadata_fetch_timeout()
        limit = asyncio.Semaphore(router_client.metadata_fetch_concurrency())

        async def _one(name: str) -> tuple[str, list[dict] | None]:
            loader = self._deferred_columns[name]
            self._column_refusals.pop(name, None)
            async with limit:
                try:
                    return name, await asyncio.wait_for(loader.load(), timeout)
                except asyncio.TimeoutError:
                    logger.warning(
                        "JDBC relation %s skipped (pid=%d): its governed field "
                        "surface did not answer within %gs",
                        name, self._pid, timeout,
                    )
                except Exception as exc:
                    if isinstance(exc, router_client.FieldSurfaceUnavailable) and exc.refusal:
                        self._column_refusals[name] = exc.refusal
                    logger.warning(
                        "JDBC relation %s skipped (pid=%d): %s: %s",
                        name, self._pid, type(exc).__name__, exc,
                    )
            return name, None

        results = await asyncio.gather(*(_one(name) for name in sorted(names)))
        loaded = 0
        for name, columns in results:
            if columns is None:
                continue
            self._table_columns[name] = columns
            self._deferred_columns.pop(name, None)
            loaded += 1
        if not loaded:
            return
        old_catalogue = self._catalogue
        self._catalogue = self._new_catalogue(self._catalogue_looker_enabled)
        if old_catalogue is not None:
            old_catalogue.close()
        logger.info(
            "JDBC relation columns loaded (pid=%d): %d of %d requested, "
            "%d relation(s) still deferred",
            self._pid, loaded, len(names), len(self._deferred_columns),
        )

    async def _run(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        governor = get_governor()
        admitted = False
        try:
            async with asyncio.timeout(settings.GATEWAY_JDBC_HANDSHAKE_TIMEOUT_SECONDS) as deadline:
                if not governor.try_acquire_startup():
                    self._refuse_connection(writer, "too many pending startup requests")
                    return
                try:
                    connect_started = time.monotonic()
                    startup = await self._read_startup(reader, writer)
                    if startup is None:
                        return
                    if startup["type"] == "cancel":
                        self._cancel_request(startup)
                        return
                finally:
                    governor.release_startup()

                admitted, reason = governor.try_acquire(self._peer_ip)
                if not admitted:
                    self._refuse_connection(writer, reason)
                    return
                if not await self._start_session(startup["params"], reader, writer, connect_started):
                    return
            try:
                await self._query_loop(reader, writer)
            except _MetadataRefused:
                return
        except TimeoutError:
            if not deadline.expired():
                raise
            # Close immediately even if a peer has stopped reading its socket.
            logger.info("JDBC startup timed out (pid=%d)", self._pid)
            if not writer.is_closing():
                writer.write(proto.error_response(
                    "Connection startup timed out.", severity="FATAL", code="57014",
                ))
        finally:
            if admitted:
                governor.release(self._peer_ip)

    def _refuse_connection(
        self, writer: asyncio.StreamWriter, reason: str | None,
    ) -> None:
        logger.warning("JDBC connection refused (pid=%d): %s", self._pid, reason)
        writer.write(proto.error_response("Connection refused.", severity="FATAL", code="53300"))
        # One small error frame. Closing the writer flushes it without keeping an
        # unadmitted client around while waiting for a writable socket.

    def _cancel_request(self, startup: dict) -> None:
        cancel_key = (startup["pid"], startup["secret"])
        with _conn_counter_lock:
            task = _inflight_tasks.get(cancel_key)
        if task is not None and not task.done():
            task.cancel()
            logger.info("JDBC CancelRequest: cancelled in-flight work (pid=%s)", startup["pid"])

    async def _read_startup(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> dict | None:
        startup = await proto.read_startup(reader)
        if startup["type"] == "ssl":
            if _ssl_context is not None:
                writer.write(proto.ssl_accept())
                try:
                    await writer.start_tls(_ssl_context)
                    self._tls_active = True
                except asyncio.CancelledError:
                    writer.close()
                    raise
                except Exception as exc:
                    logger.error("TLS handshake failed (pid=%d): %s", self._pid, exc)
                    return None
            else:
                writer.write(proto.ssl_deny())
                await writer.drain()
            startup = await proto.read_startup(reader)

        if startup["type"] in ("startup", "cancel"):
            return startup
        writer.write(proto.error_response("Unexpected startup message"))
        await writer.drain()
        return None

    async def _start_session(
        self, params: dict[str, str], reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter, connect_started: float,
    ) -> bool:
        # F-001-08: require-TLS switch. When enabled, the gateway refuses any
        # startup that is not running over a negotiated TLS channel — a client
        # configured ``sslmode=disable``, or one downgraded by an active
        # attacker who answered the SSLRequest with 'N', would otherwise send
        # the tenant password in cleartext. Fail-closed with SQLSTATE 28000
        # before the auth challenge so no credential ever crosses the wire.
        # The explicit local-development opt-out is also honoured here, matching
        # ``validate_transport_security``: it permits the configured plaintext
        # listener to reach authentication while production remains fail-closed.
        if (
            settings.GATEWAY_SSL_REQUIRED
            and not settings.GATEWAY_ALLOW_INSECURE_TRANSPORT
            and not self._tls_active
        ):
            logger.warning(
                "JDBC plaintext startup refused (pid=%d): TLS is required", self._pid
            )
            writer.write(
                proto.error_response(
                    "This server requires an SSL/TLS connection; "
                    "reconnect with sslmode=require.",
                    severity="FATAL",
                    code="28000",
                )
            )
            await writer.drain()
            return False

        application_name = params.get("application_name", "")
        if application_name:
            refusal = self._session_state_refusal(_setting_state_size("application_name", application_name))
            if refusal is not None:
                writer.write(proto.error_response(refusal[0], severity="FATAL", code=refusal[1]))
                await writer.drain()
                return False

        logger.info("Startup params (pid=%d): database=%r user=%r application_name=%r",
                     self._pid, params.get("database"), params.get("user"),
                     params.get("application_name"))
        self._startup_application_name = self._application_name = application_name
        self._client_kind = _client_kind_from_application_name(self._startup_application_name)
        if self._client_kind in _LOOKER_CLIENT_KINDS and not settings.LOOKER_GATEWAY_ENABLED:
            writer.write(proto.error_response(_LOOKER_DISABLED, severity="FATAL", code="0A000"))
            await writer.drain()
            return False
        if self._client_kind in _LOOKER_CLIENT_KINDS and not self._tls_active:
            writer.write(
                proto.error_response(
                    "Looker connections require TLS; configure SSL mode=require.",
                    severity="FATAL",
                    code="08004",
                )
            )
            await writer.drain()
            return False
        authenticated = await self._authenticate(params, reader, writer)
        if not authenticated:
            return False  # error already sent

        # Validate a named model/project hint through the cheap deployed-model
        # listing before ReadyForQuery. This preserves the clear startup error
        # without putting the full catalogue fan-out under the client's fixed
        # connection timeout.
        try:
            startup_model_valid = await self._resolve_startup_model_hint()
            startup_persona_valid = (
                startup_model_valid and await self._resolve_startup_persona_hint()
            )
        except ModelMetadataUnavailable as exc:
            logger.error(
                "JDBC startup refused (pid=%d): model listing unavailable "
                "for tenant %s: %s", self._pid, self._tenant_slug, exc,
            )
            writer.write(
                proto.error_response(
                    "Model metadata is temporarily unavailable, so this "
                    "connection cannot be given a catalogue. This is a "
                    "service fault, not an empty or missing model — retry "
                    "shortly.",
                    severity="FATAL",
                    code="08006",
                )
            )
            await writer.drain()
            return False
        if not startup_model_valid:
            scope = (
                f"project {self._project_hint!r}"
                if getattr(self, "_project_hint", None)
                else f"tenant {self._tenant_slug!r}"
            )
            writer.write(
                proto.error_response(
                    f"Unknown model {str(self._model_id)!r} in {scope}. "
                    "Connect with dbname <tenant>, <tenant>/<model>, or "
                    "<tenant>/<project>/<model> using the model's slug.",
                    severity="FATAL",
                    code="3D000",
                )
            )
            await writer.drain()
            return False
        if not startup_persona_valid:
            writer.write(
                proto.error_response(
                    f"Unknown persona {self._persona_hint!r} for this model, or it is "
                    "not assigned to you. Connect with dbname "
                    "<tenant>/<project>/<model>/<persona> using the persona's slug.",
                    severity="FATAL",
                    code="3D000",
                )
            )
            await writer.drain()
            return False

        # Complete the PostgreSQL startup handshake once authentication and a
        # supplied model hint are valid. BI clients can now stop their connect
        # timer; any first query waits in the socket while the catalogue below
        # is assembled under the query/request budget.
        writer.write(proto.startup_sequence(
            pid=self._pid, secret=self._cancel_secret, application_name=self._application_name,
        ))
        await writer.drain()
        GATEWAY_JDBC_CONNECT_DURATION.observe(time.monotonic() - connect_started)

        # Bug-10535: no metadata work before the first statement. Driver
        # start-up statements (SET, SHOW, SELECT 1, SELECT version()) are
        # answered by a catalogue with no relations; the relation list loads on
        # the first statement that needs it, a relation's columns on the first
        # statement that reads them (``_ensure_metadata``).
        self._catalogue = self._new_catalogue(settings.LOOKER_GATEWAY_ENABLED)
        self._lazy_catalogue = True
        self._metadata_pending = True
        return True

    async def _authenticate(
        self,
        params: dict[str, str],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> bool:
        """
        Authenticate using a PostgreSQL-standard challenge-response flow.

        Startup params:
          database  → tenant_slug
          user      → email
          model_id  → optional model UUID
          password  → ignored from startup params (some clients send it here,
                      but we always issue the cleartext challenge so that
                      standard clients like DBeaver work correctly)

        Flow:
          1. Send AuthenticationCleartextPassword challenge
          2. Read PasswordMessage from client
          3. If password looks like a JWT (starts with "ey"), validate directly
          4. Otherwise exchange (tenant_slug, email, password) for a JWT
        """
        raw_db = params.get("database", "default")
        # Bug-5878: the dbname accepts <tenant>, <tenant>/<model>, or
        # <tenant>/<project>/<model>. Anything else is rejected here with a
        # clear message instead of leaking a "project/model" string into the
        # query-router's UUID parsing.
        parsed_db = _parse_database_param(raw_db)
        if parsed_db is None:
            writer.write(
                proto.error_response(
                    f"Invalid database name {raw_db!r}. Use <tenant>, "
                    "<tenant>/<model>, <tenant>/<project>/<model>, or "
                    "<tenant>/<project>/<model>/<persona>.",
                    severity="FATAL",
                    code="3D000",
                )
            )
            await writer.drain()
            return False
        self._tenant_slug, self._project_hint, model_hint, self._persona_hint = parsed_db
        if model_hint and (self._persona_hint or not self._model_id):
            self._model_id = model_hint
        self._model_id = self._model_id or params.get("model_id") or None
        email = params.get("user", "").strip()
        throttle_key = (self._peer_ip, credential_cache.account_key(email.lower(), self._tenant_slug))
        governor = get_governor()
        if governor.is_throttled(throttle_key):
            RATE_LIMIT_REJECTIONS.inc()
            self._refuse_connection(writer, "too many authentication failures for this account")
            return False

        # Always issue the cleartext challenge — this is what DBeaver and
        # every standard PostgreSQL client expects.
        writer.write(proto.authentication_cleartext_password())
        await writer.drain()

        # Read the PasswordMessage the client sends in response.
        try:
            password = await proto.read_password_message(reader)
        except Exception as exc:
            # F-001-11: never leak internal detail to an unauthenticated
            # client; log the cause server-side, send a fixed message.
            logger.warning("JDBC password read failed (pid=%d): %s", self._pid, exc)
            await self._deny_auth(writer)
            return False

        if not password:
            # Bug-6933: count empty-password rejections toward the throttle.
            governor.record_auth_failure(throttle_key)
            writer.write(
                proto.error_response(
                    "Password required. Connect with user=<email> password=<password>.",
                    severity="FATAL",
                    code="28000",
                )
            )
            await writer.drain()
            return False

        # Backwards compat: if the caller already has a JWT, accept it directly.
        if password.startswith("ey"):
            try:
                payload = verify_jwt_token(password)
            except SessionTokenExpired:
                governor.record_auth_failure(throttle_key)
                await self._deny_auth(writer, expired=True)
                return False
            except ValueError as exc:
                logger.info("JDBC direct-JWT validation failed (pid=%d): %s", self._pid, exc)
                payload = None
            if payload is not None:
                # Bug-7322 (gateway consumer half): verify that the session
                # has not been revoked (user deactivated, demoted, or
                # token_version bumped) before accepting the connection.
                try:
                    await validate_session_upstream(password)
                except SessionValidationUnavailable as exc:
                    logger.info(
                        "JDBC direct-JWT session authority unavailable "
                        "(pid=%d): %s",
                        self._pid,
                        exc,
                    )
                    await self._deny_session_unavailable(writer, exc)
                    return False
                except ValueError as exc:
                    logger.info(
                        "JDBC direct-JWT session rejected (pid=%d): %s",
                        self._pid, exc,
                    )
                    governor.record_auth_failure(throttle_key)
                    await self._deny_auth(writer, expired=isinstance(exc, SessionTokenExpired))
                    return False
                # F-001-10: the database startup param is client-controlled and
                # only cosmetic (it drives current_database()/pg_database). The
                # JWT is the authoritative tenant. Reject a connection whose JWT
                # tenant does not match the requested database so a tenant-B
                # token can never be presented under a database=tenant_a label.
                if not self._tenant_matches(payload.tenant_id, self._tenant_slug):
                    logger.warning(
                        "JDBC tenant mismatch (pid=%d): jwt tenant=%r database=%r — denied",
                        self._pid, payload.tenant_id, self._tenant_slug,
                    )
                    governor.record_auth_failure(throttle_key)
                    await self._deny_auth(writer)
                    return False
                # Bug-6919: resolve placeholder database names to the JWT's
                # authoritative tenant_id so downstream code (logs, catalogue
                # cache keys, current_database()) always reflects the real
                # tenant and the placeholder never acts as a wildcard.
                if self._tenant_slug in self._PLACEHOLDER_DB_NAMES:
                    logger.info(
                        "JDBC placeholder db %r resolved to JWT tenant %r (pid=%d)",
                        self._tenant_slug, payload.tenant_id, self._pid,
                    )
                    self._tenant_slug = payload.tenant_id
                self._jwt_token = password
                self._session_user = payload.sub
                # A bearer proves possession of the token, without proving the
                # password of the account named in the startup message.
                return True
            # fall through to password exchange

        credential_scope = self._tenant_slug
        cached_token = credential_cache.get(email, password, scope=credential_scope)
        payload = None
        if cached_token:
            try:
                payload = await self._validate_password_session(cached_token)
            except SessionValidationUnavailable as exc:
                await self._deny_session_unavailable(writer, exc)
                return False
            except ValueError:
                # A rejected session says nothing about the supplied password.
                payload = None
            if payload is None:
                # Another connection may already have installed a fresh token.
                credential_cache.invalidate_token(cached_token)

        if cached_token and payload is not None:
            token = cached_token
        else:
            try:
                token = await login_for_token(
                    credential_scope, email, password, client_ip=self._peer_ip,
                )
            except Exception as exc:
                sqlstate = _login_failure_sqlstate(exc)
                logger.info("JDBC login failed (pid=%d): %s", self._pid, exc)
                if sqlstate == "28000":
                    if not cached_token:
                        credential_cache.invalidate(email, scope=credential_scope)
                    governor.record_auth_failure(throttle_key)
                    await self._deny_auth(writer)
                else:
                    await self._deny_login_failure(writer, sqlstate)
                return False
            try:
                payload = await self._validate_password_session(token)
            except SessionValidationUnavailable as exc:
                await self._deny_session_unavailable(writer, exc)
                return False
            except ValueError as exc:
                logger.info("JDBC issued-JWT rejected (pid=%d): %s", self._pid, exc)
                credential_cache.invalidate_token(token)
                governor.record_auth_failure(throttle_key)
                await self._deny_auth(writer, expired=isinstance(exc, SessionTokenExpired))
                return False
            if payload is None:
                await self._deny_login_failure(writer, "08006")
                return False
            credential_cache.put(email, password, token, scope=credential_scope)

        if credential_scope in self._PLACEHOLDER_DB_NAMES:
            self._tenant_slug = payload.tenant_id

        self._jwt_token = token
        self._session_user = payload.sub
        governor.record_auth_success(throttle_key)
        return True

    async def _validate_password_session(self, token: str) -> TokenPayload | None:
        """Return None for an unusable JWT. Live authority errors propagate."""
        try:
            payload = verify_jwt_token(token)
        except ValueError:
            logger.info("Unusable JDBC password session (pid=%d)", self._pid)
            return None
        if not self._tenant_matches(payload.tenant_id, self._tenant_slug):
            logger.warning("JDBC password session tenant mismatch (pid=%d)", self._pid)
            return None
        await validate_session_upstream(token)
        return payload

    # Bug-6919: placeholder database names that tools send when the user does
    # not specify a tenant.  After authentication, these are resolved to the
    # JWT's authoritative tenant_id so they never act as wildcards.
    _PLACEHOLDER_DB_NAMES = frozenset({"", "default", "postgres"})

    @staticmethod
    def _tenant_matches(jwt_tenant: str, database_param: str) -> bool:
        """Return True iff the JWT tenant equals the database startup param.

        F-001-10 cross-check. Fail-closed: a blank JWT tenant claim never
        matches anything, so a token without a tenant_id cannot satisfy a
        tenant-scoped connection.

        Bug-6919: placeholder database names (``"default"``, ``"postgres"``,
        ``""``) are accepted ONLY when the JWT is valid, and the caller is
        responsible for resolving ``self._tenant_slug`` to the JWT tenant
        immediately after this returns ``True``.  The previous implementation
        accepted them as unconditional wildcards, weakening defence-in-depth.
        """
        if not jwt_tenant:
            return False
        if database_param == jwt_tenant:
            return True
        # Bug-6919: accept placeholder db names only when the JWT is valid
        # (the caller resolves self._tenant_slug to jwt_tenant immediately).
        if database_param in PGWireServer._PLACEHOLDER_DB_NAMES:
            return True
        return False

    async def _deny_auth(self, writer: asyncio.StreamWriter, *, expired: bool = False) -> None:
        """Send a credential rejection without revealing account details."""
        message = (
            "Session has expired; reconnect with a current credential."
            if expired else "Authentication failed. Check the tenant, user name and password. If they are correct, ask your administrator."
        )
        writer.write(proto.error_response(message, severity="FATAL", code="28000"))
        await writer.drain()

    async def _deny_login_failure(
        self,
        writer: asyncio.StreamWriter,
        sqlstate: str,
    ) -> None:
        """Report a non-credential password-login failure.

        The response is deliberately fixed and topology-free. The caller has
        already classified 401/403 separately, so this path never invalidates
        a credential cache entry or records a failed password attempt.
        """
        detail = (
            "Authentication service is rate limiting this connection; retry "
            "later."
            if sqlstate == "53300"
            else "Authentication service is temporarily unavailable; retry "
            "the connection."
        )
        writer.write(proto.error_response(detail, severity="FATAL", code=sqlstate))
        await writer.drain()

    async def _deny_session_unavailable(
        self,
        writer: asyncio.StreamWriter,
        exc: SessionValidationUnavailable,
    ) -> None:
        """Report a temporary authority failure without counting bad auth."""
        writer.write(
            proto.error_response(
                "Session authority is temporarily unavailable; retry the "
                f"connection in about {exc.retry_after_seconds} seconds.",
                severity="FATAL",
                code="08006",
            )
        )
        await writer.drain()

    async def _revalidate_session(self) -> None:
        """G2 / grok F-001-01: re-check session revocation on a long-lived
        connection before dispatching a user query to the router.

        The connect-time handshake validates the session once (Bug-7322), but a
        pooled JDBC connection can stay open long after the user is deactivated,
        demoted, or has their token_version bumped. This mirrors the XMLA SOAP
        handlers, which call ``validate_session_upstream`` on every request.

        Raises:
            SessionRevokedError — the session is no longer valid. Callers must
                emit a SQLSTATE 28000 ErrorResponse and let ``handle_client``
                close the socket.
            SessionAuthorityUnavailableError — the authority is temporarily
                unavailable. Callers emit SQLSTATE 08006 and close the socket.
        """
        if not self._jwt_token:
            # No token: the caller's own ``if not self._jwt_token`` guard
            # already emits the 28000 "Authentication required." error.
            return
        # A signed credential past its expiry is unusable whatever the
        # authority would answer, so expiry is settled locally first and is
        # never reported as an authority outage. Every other verdict (the
        # signature was proven at sign-in) stays with the authority.
        try:
            verify_jwt_token(self._jwt_token)
        except SessionTokenExpired as exc:
            raise SessionExpiredError(str(exc)) from exc
        except ValueError:
            pass
        try:
            await validate_session_upstream(self._jwt_token)
        except SessionValidationUnavailable as exc:
            logger.info(
                "JDBC session authority unavailable mid-connection (pid=%d): %s",
                self._pid,
                exc,
            )
            raise SessionAuthorityUnavailableError(str(exc)) from exc
        except SessionTokenExpired as exc:
            raise SessionExpiredError(str(exc)) from exc
        except ValueError as exc:
            logger.info(
                "JDBC session rejected mid-connection (pid=%d): %s",
                self._pid, exc,
            )
            raise SessionRevokedError(str(exc)) from exc

    # ------------------------------------------------------------------
    # Query loop
    # ------------------------------------------------------------------

    async def _query_loop(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        # Bug-6934: per-portal execution state.  Each portal created by Bind
        # owns its SQL, result columns, result rows, result format codes, and
        # bound flag independently.  The unnamed portal ("") is the default
        # for the common single-portal flow.
        _portals: dict[str, dict] = {}
        self._portals = _portals

        # Per pgwire spec: once an error is emitted in the extended protocol,
        # all messages are skipped until the next Sync.  _error_skip tracks
        # that "aborted transaction block" state so we don't double-report.
        _error_skip: bool = False

        # Each Parse gives its statement a new number, so a portal records
        # the exact statement it was bound from and closes with it.
        _statement_numbers: dict[str, int] = {}
        _parse_count = 0

        def _new_portal(statement: str, sql: str, state: str) -> dict:
            """A portal's state. *state* is ``unbound`` (the unnamed Parse
            placeholder), ``ready`` (bound, not yet run), ``open`` (run, its
            result held for Execute), ``done`` (run to completion: the rows
            are released, the description is kept and it never runs again)
            or ``failed``. ``retained`` is the (rows, bytes) the portal holds
            against the connection's allowance."""
            return {
                "sql": sql,
                "rows": None,
                "cols": None,
                "formats": [],
                "state": state,
                "statement": (statement, _statement_numbers.get(statement)),
                "row_offset": 0,
                "notices": [],
                "retained": (0, 0),
            }

        def _admit(portal: dict, cols, rows) -> tuple[str, str] | None:
            """Hold *rows* on *portal* within the connection's allowance.

            The portals of one connection share one row cap and one byte
            ceiling (the portal row buffer cap and the query byte ceiling),
            so cursors kept open across Syncs cannot hold more together than
            one result may. Refusal is SQLSTATE 54000 and leaves every other
            portal as it was.
            """
            count = len(rows or ())
            size = sum(result_row_bytes(row) for row in rows or ())
            others = [p["retained"] for p in _portals.values() if p is not portal]
            held_rows = sum(r for r, _b in others)
            held_bytes = sum(b for _r, b in others)
            row_cap = _portal_row_buffer_cap()
            byte_cap = router_client._query_byte_ceiling()
            if (row_cap > 0 and held_rows + count > row_cap) or (
                byte_cap > 0 and held_bytes + size > byte_cap
            ):
                logger.warning(
                    "JDBC open-cursor allowance exceeded (pid=%d): %d rows / %d "
                    "bytes beside %d rows / %d bytes held",
                    self._pid, count, size, held_rows, held_bytes,
                )
                return (
                    f"Result set ({count:,} rows, {size:,} bytes) does not fit "
                    f"beside the {held_rows:,} rows and {held_bytes:,} bytes the "
                    f"open cursors of this connection hold (limits: {row_cap:,} "
                    f"rows, {byte_cap:,} bytes). Close a cursor, end the "
                    f"transaction or narrow the query.",
                    "54000",
                )
            refusal = _describe(portal, cols)
            if refusal is not None:
                return refusal
            portal.update(rows=rows, retained=(count, size), row_offset=0, state="open")
            return None

        def _describe(portal: dict, cols) -> tuple[str, str] | None:
            """Keep *cols* as the portal's result description, within the
            connection's retained-state allowance."""
            refusal = self._session_state_refusal(
                _description_state_size(cols), _description_state_size(portal["cols"]),
            )
            if refusal is None:
                portal["cols"] = cols
            return refusal

        def _finish(portal: dict, state: str) -> None:
            """Release the portal's rows; keep its description unless failed."""
            portal.update(rows=None, retained=(0, 0), row_offset=0, state=state)
            portal["notices"].clear()
            if state == "failed":
                portal["cols"] = None

        def _close_portals(names) -> None:
            """Close the named portals and release the rows they hold."""
            for name in list(names):
                portal = _portals.pop(name, None)
                if portal is not None:
                    _finish(portal, "failed")

        async def _send_page(portal: dict, max_rows: int) -> tuple[str, str] | None:
            """Send the portal's next page (all its rows when *max_rows* is 0).

            Every DataRow is encoded once BEFORE any is written, so a value
            that cannot be encoded in the binary format its column advertises
            produces an ErrorResponse, never a half-sent result the client
            would decode as garbage; the rows are then encoded again as they
            are written, with backpressure, so no encoded copy of the page is
            held. A finished portal releases its rows here.
            """
            col_oids = [oid for _, oid in portal["cols"]]
            rows = portal["rows"] or []
            offset = portal["row_offset"]
            end = len(rows) if max_rows <= 0 else min(len(rows), offset + max_rows)
            try:
                if end > offset:
                    proto.validate_result_formats(col_oids, portal["formats"])
                for i in range(offset, end):
                    proto.data_row(rows[i], portal["formats"], col_oids)
            except proto.BinaryEncodeError as exc:
                logger.error("JDBC binary encode refused (pid=%d): %s", self._pid, exc)
                _finish(portal, "failed")
                return str(exc), getattr(exc, "sqlstate", "22P03")
            for i in range(offset, end):
                writer.write(proto.data_row(rows[i], portal["formats"], col_oids))
                if (i - offset) % _WRITE_DRAIN_ROWS == _WRITE_DRAIN_ROWS - 1:
                    await writer.drain()
            for notice in portal["notices"]:
                writer.write(notice)
            portal["notices"].clear()
            if end < len(rows):
                # Bug-6935: only the requested rows, then PortalSuspended so
                # the client can fetch the next page.
                portal["row_offset"] = end
                writer.write(proto.portal_suspended())
            else:
                writer.write(proto.command_complete(f"SELECT {end - offset}"))
                _finish(portal, "done")
            return None

        async def _run_portal(portal: dict) -> tuple[str, str] | None:
            """Run a ready portal once and hold its result, or fail it."""
            try:
                cols, rows, err = await self._execute_for_extended(
                    portal["sql"], notices=portal["notices"],
                )
            except CatalogueQueryError as exc:
                _finish(portal, "failed")
                return str(exc), exc.sqlstate
            if err is None:
                portal["cols"] = cols
                cols, err = await self._conform_parameter_shape(portal)
            if err is None:
                # Prepared clients choose their decoders at statement Describe.
                # A later authoritative router type can disagree with that
                # prediction. It cannot reinterpret bytes the client already
                # expects to have another type.
                statement_name, _ = portal["statement"]
                described_oids = self._statement_result_oids.get(statement_name)
                if described_oids is not None and tuple(oid for _, oid in cols or ()) != described_oids:
                    err = ("The prepared statement's result types changed. Re-prepare the statement.", "0A000")
                else:
                    try:
                        proto.validate_result_formats(
                            [oid for _, oid in cols or ()],
                            portal["formats"],
                            validate_codes=False,
                        )
                    except proto.BinaryEncodeError as exc:
                        err = (str(exc), exc.sqlstate)
                    else:
                        err = _admit(portal, cols, rows)
            if err is not None:
                _finish(portal, "failed")
            return err

        def _cannot_run(name: str) -> bytes:
            return proto.error_response(
                f'portal "{name}" cannot be run', severity="ERROR", code="55000",
            )

        _txn_open = self._in_explicit_txn
        while True:
            # A named portal lives until Close or the end of its transaction
            # (PostgreSQL protocol): COMMIT, ROLLBACK or DISCARD on either
            # protocol ends the explicit transaction and its portals with it.
            if _txn_open and not self._in_explicit_txn:
                _close_portals(_portals)
            _txn_open = self._in_explicit_txn
            type_char, payload = await proto.read_message(reader)

            # Bug-9127: a query cycle starts at its first frontend message and
            # ends at its ReadyForQuery (after Q, or at Sync for the extended
            # protocol). The router call carries the time spent so far.
            if type_char in _QUERY_CYCLE_MESSAGES:
                request_timing.begin_query()

            # Metadata, local results and buffered portal rows also require
            # current session admission, before any response frames are sent.
            if type_char == "Q" or (type_char in {"P", "B", "D", "E"} and not _error_skip):
                try:
                    await self._revalidate_session()
                except SessionAuthorityUnavailableError:
                    writer.write(proto.error_response(
                        "Session authority is temporarily unavailable; reconnect and retry.",
                        severity="FATAL", code="08006",
                    ))
                    await writer.drain()
                    raise
                except SessionRevokedError as exc:
                    detail = ("Session has expired" if isinstance(exc, SessionExpiredError)
                              else "Session has been revoked")
                    writer.write(proto.error_response(
                        f"{detail}; reconnect to continue.", severity="FATAL", code="28000",
                    ))
                    await writer.drain()
                    raise

            if type_char == "X":  # Terminate
                return

            elif type_char == "Q":  # Simple Query
                sql = payload.rstrip(b"\x00").decode("utf-8", errors="replace")
                await self._log_sql(sql, "Q")
                # Bug-8107 F1: a Simple Query destroys the unnamed prepared
                # statement and the unnamed portal (PG protocol). Without this,
                # Parse("",A) -> Query(B) -> Bind("","") -> Execute("") would
                # bind portal "" to the STALE statement "" (=A) and run A. Drop
                # the unnamed statement/portal so a later unnamed Bind fails
                # loud (26000) instead of resurrecting stale SQL.
                self._statements.pop("", None)
                self._statement_param_oids.pop("", None)
                self._statement_declared_param_oids.pop("", None)
                _statement_numbers.pop("", None)
                self._statement_result_oids.pop("", None)
                _close_portals([""])
                try:
                    await self._handle_query(sql, writer)
                except (_MetadataIncomplete, CatalogueQueryError) as exc:
                    writer.write(proto.error_response(str(exc), code=exc.sqlstate))
                    writer.write(self._ready_for_query())
                    await writer.drain()
                finally:
                    request_timing.finish_query()

            # ----------------------------------------------------------------
            # Extended query protocol (used by DBeaver, psycopg2, pgJDBC)
            # ----------------------------------------------------------------

            elif type_char == "P":  # Parse — extract SQL, cache by statement name
                if _error_skip:
                    continue
                try:
                    stmt_name, raw_sql, declared_count, oid_offset = proto.parse_parse_message(payload)
                except proto.ParamDecodeError as exc:
                    writer.write(proto.error_response(str(exc), code=exc.sqlstate))
                    _error_skip = True
                    await writer.drain()
                    continue
                # A named prepared statement lives until Close, and the
                # portals bound from it with it: preparing the name again is
                # refused (42P05) and leaves it as it was. The unnamed
                # statement is replaced, as in PostgreSQL.
                if stmt_name and stmt_name in self._statements:
                    writer.write(proto.error_response(
                        f'prepared statement "{stmt_name}" already exists',
                        severity="ERROR",
                        code="42P05",
                    ))
                    _error_skip = True
                    await writer.drain()
                    continue
                try:
                    raw_sql = _separate_param_placeholders(raw_sql)
                    param_count = _count_param_placeholders(raw_sql)
                except proto.ParamDecodeError as exc:
                    writer.write(proto.error_response(str(exc), code=exc.sqlstate))
                    _error_skip = True
                    await writer.drain()
                    continue
                except sqlglot.errors.TokenError:
                    writer.write(proto.error_response(
                        "Could not tokenize prepared statement.", code="42601",
                    ))
                    _error_skip = True
                    await writer.drain()
                    continue
                # The statement, and for the unnamed one its placeholder
                # portal, replace what they supersede within the allowance.
                placeholder_size = 0
                released = 0
                if stmt_name == "":
                    placeholder_size = _portal_state_size("", _new_portal("", raw_sql, "unbound"))
                    if "" in self._statements:
                        released += _statement_state_size(
                            "", self._statements[""],
                            len(self._statement_param_oids.get("", ())),
                            len(self._statement_declared_param_oids.get("", ())),
                            len(self._statement_result_oids.get("", ())),
                        )
                    if "" in _portals:
                        released += _portal_state_size("", _portals[""])
                refusal = self._session_state_refusal(
                    _statement_state_size(stmt_name, raw_sql, max(param_count, declared_count), declared_count)
                    + placeholder_size, released,
                )
                if refusal is not None:
                    writer.write(proto.error_response(refusal[0], code=refusal[1]))
                    _error_skip = True
                    await writer.drain()
                    continue
                param_oids = [
                    struct.unpack_from("!I", payload, oid_offset + 4 * i)[0]
                    for i in range(declared_count)
                ]
                await self._log_sql(raw_sql, "P")
                # Bug-7591 / codex-R1-F7: reject multi-statement in Parse too
                # (PG spec: Parse must contain at most one statement).
                try:
                    _p_stmts = sqlglot.parse(raw_sql.strip().rstrip(";"), read="postgres")
                    if _p_stmts and len([s for s in _p_stmts if s is not None]) > 1:
                        writer.write(proto.error_response(
                            "Multi-statement queries are not supported by the "
                            "Tessallite gateway. Submit each statement individually.",
                            severity="ERROR",
                            code="0A000",
                        ))
                        _error_skip = True
                        await writer.drain()
                        continue
                except Exception:
                    pass
                # Infer once at Parse; Describe and every Bind must use the
                # same OIDs, with client declarations taking precedence.
                model_columns = None
                if any(i >= len(param_oids) or not param_oids[i] for i in range(param_count)):
                    try:
                        await self._ensure_metadata(raw_sql, writer, describe_only=True, validate=True)
                        if self._catalogue is not None:
                            model_columns = self._table_columns
                    except _MetadataIncomplete:
                        pass  # Infer from the next rule, without stale model types.
                    except CatalogueQueryError as exc:
                        writer.write(proto.error_response(str(exc), code=exc.sqlstate))
                        _error_skip = True
                        await writer.drain()
                        continue
                declared_param_oids = param_oids
                param_oids = _parameter_type_oids(
                    raw_sql, param_oids, model_columns,
                )
                refusal = self._session_state_refusal(
                    _statement_state_size(stmt_name, raw_sql, len(param_oids), len(declared_param_oids))
                    + placeholder_size, released,
                )
                if refusal is not None:
                    writer.write(proto.error_response(refusal[0], code=refusal[1]))
                    _error_skip = True
                    await writer.drain()
                    continue
                self._statements[stmt_name] = raw_sql
                self._statement_result_oids.pop(stmt_name, None)
                self._statement_param_oids[stmt_name] = param_oids
                self._statement_declared_param_oids[stmt_name] = declared_param_oids
                _parse_count += 1
                _statement_numbers[stmt_name] = _parse_count
                # Bug-8107 F1: ONLY an unnamed Parse touches the unnamed portal.
                # It seeds the metadata placeholder (unbound) that preserves the
                # unnamed describe-before-bind flow (F-001-01/Bug-6056) while
                # leaving ``bound`` False so Execute cannot run it before Bind.
                # A NAMED Parse must NOT populate portal "" — doing so let a
                # later Execute("") silently run the named statement's SQL with
                # no Bind. Portal existence is no longer a proxy for "bound".
                if stmt_name == "":
                    _close_portals([""])
                    _portals[""] = _new_portal("", raw_sql, "unbound")
                writer.write(proto.parse_complete())
                await writer.drain()

            elif type_char == "B":  # Bind — extract params and result format codes
                if _error_skip:
                    continue
                # Bug-5187: resolve the param OIDs BEFORE parsing the Bind
                # payload so binary parameter decoding uses the declared types
                # from the Parse message rather than a byte-length heuristic.
                _portal_peek, _stmt_peek = proto.peek_bind_names(payload)
                # Bug-8107: an unknown/un-Parse'd statement name must be
                # rejected outright — NEVER silently fall back to the
                # unnamed portal's SQL, which would bind (and later execute)
                # a completely different statement than the one the client
                # named. SQLSTATE 26000 = invalid_sql_statement_name.
                if _stmt_peek not in self._statements:
                    writer.write(proto.error_response(
                        f"prepared statement {_stmt_peek!r} does not exist",
                        severity="ERROR",
                        code="26000",
                    ))
                    _error_skip = True
                    await writer.drain()
                    continue
                # Parse records a statement's SQL and its resolved parameter
                # OIDs (declarations first, then SQL context) together; they
                # drive binary Bind decoding and safe literal substitution.
                raw_sql = self._statements[_stmt_peek]
                param_oids = self._statement_param_oids[_stmt_peek]
                # Wave C #6: parameter decode + literal termination happen here.
                # A parameter the gateway cannot terminate into a safe typed
                # literal (unsupported OID, or a binary encoding it cannot decode
                # exactly) fails with a STABLE protocol error — never a guessed
                # value that could silently change a number.
                try:
                    # An unresolved Parse parameter is advertised as TEXT;
                    # decode its binary value with that wire type. Keep zero
                    # for substitution so untyped SQL retains its semantics.
                    portal_name, _stmt, params, result_formats = proto.parse_bind_parameters(
                        payload, param_oids=param_oids,
                        undeclared_oid=_ADVERTISED_PARAM_OID,
                        expected_param_count=len(param_oids),
                    )
                    # A malformed Bind takes precedence over a duplicate portal.
                    # Check the incoming statement before allocating a portal. Default
                    # and scalar formats need no extra metadata work. A command
                    # without a tuple descriptor ignores formats, as PostgreSQL
                    # PortalSetResultFormat does. Never execute a model probe.
                    if len(result_formats) > 1 and not _is_side_effecting_housekeeping(raw_sql):
                        await self._ensure_metadata(raw_sql, writer, describe_only=True)
                        shape = await self._describe_columns_for_client(raw_sql, param_oids)
                        if shape is None:
                            raise proto.ParamDecodeError(
                                "The declared result shape is unavailable for per-column formats.",
                                sqlstate="0A000",
                            )
                        if len(result_formats) != len(shape):
                            raise proto.ParamDecodeError(
                                f"bind message has {len(result_formats)} result formats but query has {len(shape)} columns",
                                sqlstate="08P01",
                            )
                    if portal_name and portal_name in _portals:
                        raise proto.ParamDecodeError(
                            f'cursor "{portal_name}" already exists', sqlstate="42P03",
                        )
                    # Only the unnamed portal can replace an existing binding.
                    released = (
                        _portal_state_size(portal_name, _portals[portal_name])
                        if portal_name in _portals else 0
                    )
                    portal = _new_portal(_stmt_peek, "", "ready")
                    portal["param_sql"] = raw_sql if params else None
                    portal["param_oids"] = param_oids
                    portal["formats"] = result_formats
                    if params:
                        available = self._session_state_remaining(released) - _portal_state_size(portal_name, portal)
                        portal["sql"] = _substitute_params(
                            raw_sql, params, param_oids,
                            null_type_oids=self._statement_declared_param_oids.get(_stmt_peek),
                            max_chars=available,
                        )
                    else:
                        portal["sql"] = raw_sql
                except (proto.ParamDecodeError, _MetadataIncomplete, CatalogueQueryError) as exc:
                    writer.write(proto.error_response(
                        str(exc),
                        severity="ERROR",
                        code=getattr(exc, "sqlstate", "0A000"),
                    ))
                    _error_skip = True
                    await writer.drain()
                    continue
                refusal = self._session_state_refusal(_portal_state_size(portal_name, portal), released)
                if refusal is not None:
                    writer.write(proto.error_response(refusal[0], code=refusal[1]))
                    _error_skip = True
                    await writer.drain()
                    continue
                _close_portals([portal_name])
                _portals[portal_name] = portal
                if params:
                    logger.debug("Bind substitution (pid=%d portal=%r): %s",
                                 self._pid, portal_name, portal["sql"][:300])
                writer.write(proto.bind_complete())
                await writer.drain()

            elif type_char == "D":  # Describe portal/statement
                if _error_skip:
                    continue
                describe_type = chr(payload[0]) if payload else "P"
                describe_name = payload[1:].rstrip(b"\x00").decode("utf-8", errors="replace") if len(payload) > 1 else ""
                if describe_type == "S":
                    # Bug-8107: same rule as Bind — an unknown/un-Parse'd
                    # statement name is rejected, never silently described
                    # against the unnamed statement's SQL.
                    if describe_name not in self._statements:
                        writer.write(proto.error_response(
                            f"prepared statement {describe_name!r} does not exist",
                            severity="ERROR",
                            code="26000",
                        ))
                        _error_skip = True
                        await writer.drain()
                        continue
                    # Statement-level Describe: the parameter types Parse
                    # resolved for this statement.
                    stmt_sql = self._statements[describe_name]
                    param_oids = self._statement_param_oids[describe_name]
                    parameters = proto.parameter_description([
                        oid or _ADVERTISED_PARAM_OID for oid in param_oids
                    ])
                    # Statement-Describe returns RowDescription from metadata;
                    # never executes the query.
                    if not stmt_sql:
                        writer.write(parameters)
                        writer.write(proto.no_data())
                        await writer.drain()
                        continue
                    try:
                        await self._ensure_metadata(stmt_sql, writer, describe_only=True)
                        derived = await self._describe_columns_for_client(
                            stmt_sql, param_oids,
                        )
                    except (_MetadataIncomplete, CatalogueQueryError) as exc:
                        writer.write(proto.error_response(str(exc), code=exc.sqlstate))
                        _error_skip = True
                        await writer.drain()
                        continue
                    if derived is not None:
                        refusal = self._session_state_refusal(
                            4 * len(derived), 4 * len(self._statement_result_oids.get(describe_name, ())),
                        )
                        if refusal is not None:
                            writer.write(proto.error_response(refusal[0], code=refusal[1]))
                            _error_skip = True
                            await writer.drain()
                            continue
                        self._statement_result_oids[describe_name] = tuple(oid for _, oid in derived)
                    writer.write(parameters)
                    if derived is not None:
                        writer.write(proto.row_description(derived, []))
                    else:
                        self._statement_result_oids.pop(describe_name, None)
                        writer.write(proto.no_data())
                    await writer.drain()
                    continue

                # Portal-level Describe (describe_type == "P").
                # Bug-8107: a portal that was never created by Bind (or, for
                # the unnamed portal, by Parse — see the F-001-01/Bug-6056
                # describe-before-bind flow just below) is an invalid cursor.
                # NEVER auto-vivify it into a fake empty result — reject with
                # SQLSTATE 34000 (invalid_cursor_name).
                if describe_name not in _portals:
                    writer.write(proto.error_response(
                        f"portal {describe_name!r} does not exist",
                        severity="ERROR",
                        code="34000",
                    ))
                    _error_skip = True
                    await writer.drain()
                    continue
                portal = _portals[describe_name]
                if portal["state"] == "failed":
                    writer.write(_cannot_run(describe_name))
                    _error_skip = True
                    await writer.drain()
                    continue
                if portal["state"] in ("open", "done"):
                    # Already run: describe its result, never run it again.
                    if portal["cols"] is not None:
                        writer.write(proto.row_description(portal["cols"], portal["formats"]))
                    else:
                        writer.write(proto.no_data())
                    await writer.drain()
                    continue
                if not portal["sql"]:
                    writer.write(proto.no_data())
                    await writer.drain()
                    continue
                # A catalogue statement is described from the catalogue layout,
                # so its relation columns load at Execute, where its rows need
                # them; a model query still loads the relations it reads.
                try:
                    await self._ensure_metadata(portal["sql"], writer, describe_only=True)
                except (_MetadataIncomplete, CatalogueQueryError) as exc:
                    writer.write(proto.error_response(str(exc), code=exc.sqlstate))
                    _error_skip = True
                    await writer.drain()
                    continue

                # F-001-01 / Bug-6056 — execute the user query at most once.
                if portal["state"] == "unbound":
                    try:
                        derived = await self._describe_columns_for_client(
                            portal["sql"], self._statement_param_oids.get(describe_name),
                        )
                    except CatalogueQueryError as exc:
                        writer.write(proto.error_response(str(exc), code=exc.sqlstate))
                        _error_skip = True
                        await writer.drain()
                        continue
                    if derived is not None:
                        err = _describe(portal, derived)
                        if err is not None:
                            writer.write(proto.error_response(err[0], code=err[1]))
                            _error_skip = True
                        else:
                            writer.write(proto.row_description(derived, portal["formats"]))
                    else:
                        portal["cols"] = None
                        writer.write(proto.no_data())
                    await writer.drain()
                    continue

                # Bug-6592 F4: Describe must be metadata-ONLY. For a bound
                # housekeeping command (SET LOCAL, COMMIT, ROLLBACK, DISCARD,
                # RESET, BEGIN...) the execution helper mutates connection state
                # — capturing a var, clearing LOCAL scope, closing the explicit
                # transaction. Running it during Describe would apply that side
                # effect BEFORE the client's Execute (e.g. describing a bound
                # COMMIT would clear LOCAL too early; describing a bound SET
                # LOCAL would take effect without ever executing). These
                # commands produce no result columns: answer NoData and leave
                # the portal unexecuted so the later Execute performs it.
                if _is_side_effecting_housekeeping(portal["sql"]):
                    writer.write(proto.no_data())
                    await writer.drain()
                    continue

                # A catalogue statement is described from its columns, as its
                # statement Describe is; it runs, once, at Execute, where its
                # time and result limits apply.
                if (
                    self._catalogue is not None
                    and not portal["sql"].lstrip().upper().startswith("SHOW ")
                    and self._catalogue.references_catalogue(portal["sql"])
                ):
                    try:
                        described = await self._run_catalogue(portal["sql"], run="describe")
                    except CatalogueQueryError as exc:
                        writer.write(proto.error_response(
                            f"Catalogue query failed: {exc}", code=exc.sqlstate))
                        _finish(portal, "failed")
                        _error_skip = True
                        await writer.drain()
                        continue
                    if described:
                        # Shaped as Execute will shape the result it runs.
                        portal["cols"] = list(described)
                        cols, err = await self._conform_parameter_shape(portal)
                        if err is None:
                            err = _describe(portal, cols)
                        if err is not None:
                            writer.write(proto.error_response(err[0], code=err[1]))
                            _finish(portal, "failed")
                            _error_skip = True
                        else:
                            try:
                                proto.validate_result_formats(
                                    [oid for _, oid in cols or ()],
                                    portal["formats"],
                                    validate_codes=False,
                                )
                            except proto.BinaryEncodeError as exc:
                                writer.write(proto.error_response(str(exc), code=exc.sqlstate))
                                _finish(portal, "failed")
                                _error_skip = True
                            else:
                                writer.write(proto.row_description(cols, portal["formats"]))
                        await writer.drain()
                        continue

                # The result is held for Execute, so the query runs once. A
                # catalogue statement run here reads its rows now, so the
                # relation columns they need load first, as at Execute.
                if self._catalogue is not None and self._catalogue.references_catalogue(
                    portal["sql"],
                ):
                    try:
                        await self._resolve_statement_columns(portal["sql"])
                    except (_MetadataIncomplete, CatalogueQueryError) as exc:
                        writer.write(proto.error_response(str(exc), code=exc.sqlstate))
                        _error_skip = True
                        await writer.drain()
                        continue
                err = await _run_portal(portal)
                if err is not None:
                    writer.write(proto.error_response(err[0], code=err[1]))
                    _error_skip = True
                elif portal["cols"] is not None:
                    writer.write(proto.row_description(portal["cols"], portal["formats"]))
                else:
                    writer.write(proto.no_data())
                await writer.drain()

            elif type_char == "E":  # Execute → DataRow* + CommandComplete
                if _error_skip:
                    continue
                # Bug-6934: resolve the portal name from the Execute payload.
                # Bug-6935: also parse the max-rows field (int32 after the
                # null-terminated portal name; 0 means unlimited).
                _e_parts = payload.split(b"\x00", 1) if payload else [b"", b""]
                exec_portal_name = _e_parts[0].decode("utf-8", errors="replace")
                _e_tail = _e_parts[1] if len(_e_parts) > 1 else b""
                max_rows = struct.unpack("!i", _e_tail[:4])[0] if len(_e_tail) >= 4 else 0
                # Bug-8107: reject Execute against a portal that was never
                # created by Bind (or Parse, for the unnamed-portal flow) —
                # never silently treat it as an empty "SELECT 0" success.
                # SQLSTATE 34000 (invalid_cursor_name).
                if exec_portal_name not in _portals:
                    writer.write(proto.error_response(
                        f"portal {exec_portal_name!r} does not exist",
                        severity="ERROR",
                        code="34000",
                    ))
                    _error_skip = True
                    await writer.drain()
                    continue
                portal = _portals[exec_portal_name]
                # Bug-8107 F1: Execute requires a portal that Bind actually
                # bound. The unnamed portal can EXIST after an unnamed Parse
                # (the describe-before-bind placeholder) yet never have been
                # bound; executing it would run the statement with no
                # parameters and no Bind. Reject 34000 (invalid_cursor_name)
                # rather than silently execute the wrong/parameterless SQL.
                if portal["state"] == "unbound":
                    writer.write(proto.error_response(
                        f"portal {exec_portal_name!r} is not bound",
                        severity="ERROR",
                        code="34000",
                    ))
                    _error_skip = True
                    await writer.drain()
                    continue
                # A failed portal, or a finished command, cannot run again
                # (55000, as PostgreSQL). A finished query has no more rows:
                # it answers SELECT 0 and never re-runs its query.
                if portal["state"] == "failed" or (
                    portal["state"] == "done" and portal["cols"] is None
                ):
                    writer.write(_cannot_run(exec_portal_name))
                    _error_skip = True
                    await writer.drain()
                    continue
                if portal["state"] == "done":
                    writer.write(proto.command_complete("SELECT 0"))
                    await writer.drain()
                    continue
                # Run it now when Describe did not (parameterised queries —
                # real params arrive via Bind after Describe).
                if portal["state"] == "ready" and portal["sql"]:
                    try:
                        await self._ensure_metadata(portal["sql"], writer)
                    except (_MetadataIncomplete, CatalogueQueryError) as exc:
                        writer.write(proto.error_response(str(exc), code=exc.sqlstate))
                        _error_skip = True
                        await writer.drain()
                        continue
                    err = await _run_portal(portal)
                    if err is not None:
                        writer.write(proto.error_response(err[0], code=err[1]))
                        _error_skip = True
                        await writer.drain()
                        continue

                if portal["cols"] is None:
                    for notice in portal["notices"]:
                        writer.write(notice)
                    portal["notices"].clear()
                    writer.write(proto.command_complete(
                        _housekeeping_command_tag(portal["sql"]),
                    ))
                    _finish(portal, "done")
                else:
                    # Extended Execute returns data only. Metadata is emitted
                    # by Describe, never implicitly alongside these rows.
                    err = await _send_page(portal, max_rows)
                    if err is not None:
                        writer.write(proto.error_response(err[0], severity="ERROR", code=err[1]))
                        _error_skip = True
                await writer.drain()

            elif type_char == "S":  # Sync — flush, clear error state, signal ready
                _error_skip = False
                # Bug-6592 F4: Sync ends an IMPLICIT transaction, and with it
                # every portal and the transaction-scoped SET LOCAL values.
                # Inside an EXPLICIT BEGIN the transaction spans Syncs and only
                # COMMIT/ROLLBACK ends it, so portals stay open for a cursor to
                # fetch its next page and LOCAL is retained.
                if not self._in_explicit_txn:
                    _close_portals(_portals)
                    self._session_vars_local.clear()
                writer.write(self._ready_for_query())
                await writer.drain()
                request_timing.finish_query()

            elif type_char == "H":  # Flush — drain buffered output immediately
                await writer.drain()

            elif type_char == "C":  # Close statement/portal
                if payload and len(payload) > 1:
                    close_type = chr(payload[0])
                    close_name = payload[1:].rstrip(b"\x00").decode("utf-8", errors="replace")
                    if close_type == "S" and close_name in self._statements:
                        # Closing a statement closes the portals bound from it.
                        owned = (close_name, _statement_numbers.pop(close_name, None))
                        self._statement_result_oids.pop(close_name, None)
                        _close_portals(
                            [n for n, p in _portals.items() if p["statement"] == owned])
                        del self._statements[close_name]
                        self._statement_param_oids.pop(close_name, None)
                        self._statement_declared_param_oids.pop(close_name, None)
                    elif close_type == "P":
                        # Bug-6934: close the named portal.
                        _close_portals([close_name])
                writer.write(proto.close_complete())
                await writer.drain()

            else:
                logger.debug("Unsupported message type '%s' (pid=%d)", type_char, self._pid)
                writer.write(proto.error_response(f"Unsupported message type: {type_char}", code="0A000"))
                writer.write(self._ready_for_query())
                await writer.drain()

    # ------------------------------------------------------------------
    # Query dispatch
    # ------------------------------------------------------------------

    def _ready_for_query(self) -> bytes:
        """ReadyForQuery carrying the connection's transaction status: in a
        transaction block between BEGIN and its COMMIT/ROLLBACK, else idle."""
        return proto.ready_for_query(
            proto.TXN_IN_TXN if self._in_explicit_txn else proto.TXN_IDLE,
        )

    async def _run_catalogue(self, sql: str, *, run: str = "execute"):
        """Run one statement on this connection's catalogue, bounded.

        *run* is the catalogue method: ``execute``, ``evaluate_constant_select``
        or ``describe``. The statement's deadline
        (``gateway.jdbc_catalogue_statement_timeout_seconds``) starts when it
        is admitted here, so time spent waiting for a catalogue worker counts
        against it. It waits for a catalogue slot (one per worker) before it
        is handed to the pool. Its result is held to the portal row cap and
        the query byte ceiling as it is read. A CancelRequest or the deadline
        stops it with SQLSTATE 57014: while waiting for a slot it is never
        handed to the pool; handed over but not started, it is withdrawn and
        never touches the catalogue (its slot is freed when its worker takes
        it up); running, it is stopped, and the call returns only once it
        has, so the catalogue never runs two statements at once.
        """
        # Eager catalogues have no lazy preparation phase. A lazy statement
        # already validated policy before installing its requested columns.
        if run != "evaluate_constant_select" and _statement_needs_metadata(sql):
            if not self._lazy_catalogue:
                await self._refresh_catalogue_if_stale()
            if self._catalogue_refresh_failed_since is not None:
                raise CatalogueQueryError(
                    "The table and column list cannot be checked against the current "
                    "access policy right now; retry shortly.",
                    "57P03",
                )
        catalogue = self._catalogue
        deadline = time.monotonic() + system_snapshot_get(
            "gateway.jdbc_catalogue_statement_timeout_seconds",
        )
        cancel = threading.Event()
        loop = asyncio.get_running_loop()
        slots = _catalogue_slots()
        lock = threading.Lock()
        state = {"started": False, "withdrawn": False}
        method = getattr(catalogue, run)
        limits = {
            "max_rows": _portal_row_buffer_cap(),
            "max_bytes": router_client._query_byte_ceiling(),
        }
        future: asyncio.Future | None = None

        def free_slot() -> None:
            try:
                loop.call_soon_threadsafe(slots.release)
            except RuntimeError:  # the loop has closed: nothing waits on it
                pass

        def job():
            try:
                with lock:
                    if state["withdrawn"]:
                        return None
                    state["started"] = True
                return method(sql, deadline=deadline, cancel=cancel, **limits)
            finally:
                free_slot()

        async def admitted():
            nonlocal future
            await slots.acquire()
            try:
                future = asyncio.wrap_future(_CATALOGUE_EXECUTOR.submit(job))
            except BaseException:
                slots.release()
                raise
            return await asyncio.shield(future)

        async def stop() -> None:
            cancel.set()
            if future is None:
                return  # still waiting for a slot: never handed to the pool
            with lock:
                if not state["started"]:
                    state["withdrawn"] = True
                    return  # handed over, not started: it never runs
            catalogue.interrupt()
            try:
                await future
            except Exception:  # noqa: BLE001 - the statement was stopped
                pass

        try:
            return await self._run_cancellable(asyncio.wait_for(
                admitted(), max(deadline - time.monotonic(), 0),
            ))
        except TimeoutError:
            await stop()
            raise CatalogueQueryError(
                "canceling statement due to statement timeout", "57014",
            ) from None
        except asyncio.CancelledError:
            await stop()
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            raise CatalogueQueryError(
                "canceling statement due to user request", "57014",
            ) from None

    async def _execute_admitted_query(self, **request):
        """Charge the client query inside the cancellable execution task."""
        await check_gateway_query_ingress(self._tenant_slug)
        admission = admitted_query_bearer.set(request["jwt_token"])
        try:
            return await execute_query(**request)
        finally:
            admitted_query_bearer.reset(admission)

    async def _run_cancellable_metadata(self, coro):
        """Translate targeted metadata cancellation into a protocol statement error."""
        try:
            return await self._run_cancellable(coro)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            raise CatalogueQueryError("canceling statement due to user request", "57014") from None

    async def _run_cancellable(self, coro):
        """Run *coro* as a cancellable task registered in the inflight map.

        Bug-5188: wraps the query in an asyncio Task and registers it
        under ``(pid, cancel_secret)`` so a CancelRequest on a separate
        socket can look it up and cancel it. On cancellation, raises
        ``asyncio.CancelledError`` which the caller translates to an
        ErrorResponse with SQLSTATE 57014 (query_canceled).
        """
        cancel_key = (self._pid, self._cancel_secret)
        # Wrap the coroutine in an inner Task so it can be cancelled
        # independently via the inflight registry.
        inner = asyncio.ensure_future(coro)
        with _conn_counter_lock:
            _inflight_tasks[cancel_key] = inner
        try:
            return await inner
        finally:
            with _conn_counter_lock:
                _inflight_tasks.pop(cancel_key, None)

    async def _persona_cls_fingerprint(self) -> tuple[str, ...] | None:
        """Read the live audience revisions before reusing a governed catalogue."""
        if not self._model_id:
            return None
        if not self._cls_project_id:
            self._cls_project_id = await router_client._resolve_project_id(
                self._model_id, self._tenant_slug, self._jwt_token
            )
        if not self._cls_project_id:
            return None

        personas = await router_client.get_model_personas(
            self._model_id,
            self._tenant_slug,
            self._jwt_token,
            project_id=self._cls_project_id,
            require_available=True,
        )
        if not isinstance(personas, list):
            return None
        revisions = []
        for persona in personas:
            revision = persona.get("catalogue_policy_revision") if isinstance(persona, dict) else None
            if not isinstance(revision, str) or not revision:
                return None
            revisions.append(revision)
        # The token includes the persona identity, so additions and removals
        # invalidate the catalogue and display ordering does not.
        return tuple(sorted(revisions))

    def _note_catalogue_refresh_failed(self, now: float) -> None:
        if self._catalogue_refresh_failed_since is None:
            self._catalogue_refresh_failed_since = now

    async def _refresh_catalogue_if_stale(self) -> bool:
        """Revalidate the live model revision before reusing connection metadata.

        The revision read, the reuse decision and any rebuild run as one
        cancellable statement step, so a CancelRequest stops each of them.
        """
        if self._metadata_pending:
            return False
        return await self._run_cancellable_metadata(self._revalidate_catalogue())

    async def _revalidate_catalogue(self) -> bool:
        ttl = _catalogue_cls_ttl()
        now = time.monotonic()
        # A new policy generation bypasses the burst TTL on every connection.
        current_revision: tuple[str, ...] | None = None
        try:
            current_revision, _, _ = await router_client.current_metadata_revision(
                self._model_id, self._cls_project_id,
                self._tenant_slug, self._jwt_token,
                **({} if self._derived_relations_listed else {"named_queries": False}),
            )
        except Exception as exc:
            logger.warning(
                "Catalogue revision could not be validated (pid=%d): %s",
                self._pid, exc,
            )
        if (
            self._catalogue_refresh_failed_since is None
            and current_revision is not None
            and current_revision == self._catalogue_metadata_revision
            and (now - self._catalogue_built_at) < ttl
        ):
            return True

        return await self._refresh_catalogue(now, current_revision)

    async def _refresh_catalogue(
        self, now: float, current_revision: tuple[str, ...] | None,
    ) -> bool:
        # Bug-10130: validate cheaply before paying for the fan-out. The full
        # refresh below costs 8 model-service calls (~1.8s); one persona read
        # costs one. When the persona state is byte-identical to what this
        # catalogue was built from, there is nothing for the refresh to change.
        #
        # Fail-closed in both directions: no baseline, or a validator that could
        # not be computed, falls through to the full refresh rather than assuming
        # the catalogue is current.
        cls_fingerprint: tuple[str, ...] | None = None
        try:
            cls_fingerprint = await self._persona_cls_fingerprint()
        except Exception as exc:
            logger.warning(
                "Bug-10130: CLS validator failed (pid=%d): %s — falling through "
                "to the full metadata refresh",
                self._pid, exc,
            )
        if (
            cls_fingerprint is not None
            and self._catalogue_cls_fingerprint is not None
            and cls_fingerprint == self._catalogue_cls_fingerprint
            and current_revision is not None
            and current_revision == self._catalogue_metadata_revision
        ):
            self._catalogue_built_at = now
            self._catalogue_refresh_failed_since = None
            return True

        # Re-fetch model metadata (includes CLS-filtered column lists).
        # Bug-10535: a lazily loaded catalogue re-lists with the columns
        # deferred again, so each relation re-binds its governed field surface
        # on its next use instead of the whole workspace re-binding now.
        _defer = {"defer_field_surfaces": True} if self._lazy_catalogue else {}
        if not self._derived_relations_listed:
            _defer["defer_derived_relations"] = True
        try:
            (
                model_names,
                table_columns,
                table_model_id,
                table_descriptions,
                table_trust_meta,
                table_persona_id,
                table_include_hidden,
                table_query_name,
                table_foreign_keys,
                table_row_estimates,
                looker_relations,
                table_project_slug,
                deferred_columns,
            ) = _unpack_metadata(await fetch_model_metadata(
                self._model_id,
                self._tenant_slug,
                self._jwt_token,
                project_slug=getattr(self, "_project_hint", None) or getattr(
                    self, "_served_project_slug", None,
                ),
                project_id=self._cls_project_id or None,
                **_defer,
                **({"persona_id": self._persona_id} if self._persona_id else {}),
            ))
        except Exception as exc:
            logger.warning(
                "Bug-7043: catalogue CLS refresh failed (pid=%d): %s — "
                "keeping existing catalogue (fail-closed: stale catalogue "
                "retains the PRIOR restriction set, not an unrestricted set)",
                self._pid, exc,
            )
            # Retain the previous snapshot so an independent retry can replace it.
            self._note_catalogue_refresh_failed(now)
            return False

        # Check if anything actually changed before paying the rebuild cost.
        # Compare the full metadata snapshot including persona IDs and
        # hidden-column flags, not just column lists, so a persona
        # reassignment with the same column names is detected.
        if (
            not deferred_columns
            and model_names == self._model_names
            and table_columns == self._table_columns
            and table_persona_id == self._table_persona_id
            and table_include_hidden == self._table_include_hidden
            and table_model_id == self._table_model_id
        ):
            # Metadata unchanged — update timestamp, skip rebuild.
            # Bug-10130: the catalogue demonstrably matches this persona state,
            # so record it as the validator baseline. Only the paths that end
            # with a catalogue reflecting the fingerprint store it; every
            # fail-closed return above deliberately does not, or the next
            # validation would report "current" for CLS never applied.
            self._catalogue_cls_fingerprint = cls_fingerprint
            self._catalogue_metadata_revision = current_revision
            self._catalogue_built_at = now
            self._catalogue_refresh_failed_since = None
            return True

        # Metadata changed — build the replacement catalogue BEFORE
        # swapping instance state, so a constructor failure leaves the
        # prior catalogue intact (atomic swap).
        looker_enabled = settings.LOOKER_GATEWAY_ENABLED

        try:
            new_catalogue = self._configure_session_catalogue(CatalogueDB(
                model_names=model_names,
                table_columns=table_columns,
                table_descriptions=table_descriptions,
                table_trust_meta=table_trust_meta,
                table_model_id=table_model_id,
                table_foreign_keys=table_foreign_keys,
                table_row_estimates=table_row_estimates,
                looker_enabled=looker_enabled,
                looker_relations=looker_relations,
                tenant_slug=self._tenant_slug,
                table_project_slug=table_project_slug,
                session_user=self._session_user,
                session_settings=self._catalogue_settings(),
            ))
        except Exception as exc:
            logger.warning(
                "Bug-7043: catalogue rebuild failed (pid=%d): %s — "
                "keeping prior catalogue",
                self._pid, exc,
            )
            self._catalogue_built_at = now
            self._note_catalogue_refresh_failed(now)
            return False

        # Atomic swap: update instance state only after successful build
        old_catalogue = self._catalogue
        self._catalogue = new_catalogue
        self._catalogue_looker_enabled = looker_enabled
        self._model_names = list(model_names)
        self._table_columns = dict(table_columns)
        self._deferred_columns = dict(deferred_columns)
        self._start_column_warmup()
        self._table_model_id = table_model_id
        self._table_descriptions = table_descriptions
        self._table_trust_meta = table_trust_meta
        self._table_persona_id = table_persona_id
        self._table_include_hidden = table_include_hidden
        self._table_query_name = table_query_name
        self._table_foreign_keys = table_foreign_keys
        self._table_row_estimates = table_row_estimates
        self._looker_relations = looker_relations
        self._table_project_slug = table_project_slug
        self._catalogue_built_at = time.monotonic()
        self._catalogue_refresh_failed_since = None
        # Bug-10130: the new catalogue was built from this persona state, so it
        # becomes the validator baseline. Set only here and on the
        # metadata-unchanged path — never on a fail-closed return.
        self._catalogue_cls_fingerprint = cls_fingerprint
        self._catalogue_metadata_revision = current_revision

        if old_catalogue is not None:
            old_catalogue.close()

        logger.info(
            "Bug-7043: catalogue rebuilt after CLS refresh (pid=%d, "
            "tables=%d)",
            self._pid, len(self._model_names),
        )
        return True

    def _portal_buffer_cap_error(self, row_count: int) -> tuple[str, str] | None:
        """Bug-8108: reject an oversized portal row buffer, fail closed.

        ``_execute_for_extended`` materialises the full result before
        Describe/Execute can page it out — PortalSuspended only bounds how
        many rows go on the wire per Execute call, not how many the gateway
        buffers in memory. Returns an ``(detail, sqlstate)`` error tuple
        (SQLSTATE 54000, program_limit_exceeded) when *row_count* exceeds the
        configured cap, else ``None``.
        """
        cap = _portal_row_buffer_cap()
        if cap <= 0 or row_count <= cap:
            return None
        logger.warning(
            "Bug-8108: portal row buffer cap exceeded (pid=%d): %d rows > "
            "cap %d",
            self._pid, row_count, cap,
        )
        return (
            f"Result set ({row_count:,} rows) exceeds the configured JDBC "
            f"portal row buffer cap ({cap:,} rows). Narrow the query (add "
            f"filters or a LIMIT clause) to reduce the result size.",
            "54000",
        )

    def _finalize_extended_result(
        self, col_desc: list | None, rows: list | None
    ) -> tuple[list | None, list | None, tuple[str, str] | None]:
        """Bug-8108 F2: single choke point every extended-protocol row producer
        returns through, so the portal row-buffer cap is enforced uniformly —
        catalogue results AND both query-router branches — before any DataRow
        reaches the wire. Returns the ``(col_desc, rows, None)`` success tuple,
        or ``(None, None, error)`` when the cap is exceeded.

        The cap was previously duplicated inline in only the two router
        branches, so a catalogue-backed portal returning more than the cap
        slipped through (``_catalogue.execute`` returned before any cap check).
        """
        err = self._portal_buffer_cap_error(len(rows or []))
        if err is not None:
            return None, None, err
        return col_desc, rows, None

    async def _execute_for_extended(
        self, sql: str, *, notices: list[bytes] | None = None,
    ) -> tuple[list | None, list | None, tuple[str, str] | None]:
        """
        Run a query and return (col_desc, rows, error).

        On success: error is None.  Empty/DDL-style results return
        (None, None, None).  On failure: error is ``(detail, sqlstate)`` so
        the caller can emit an accurate ErrorResponse over the extended-query
        protocol (DBeaver, pgJDBC, psycopg2).
        """
        if not sql.strip():
            return None, None, None

        # SET / SHOW / transaction control are driver housekeeping.
        # Bug-6592 F4: normalise a single trailing ``;`` so ``COMMIT;`` etc.
        # match the exact-string classifiers (otherwise LOCAL scope leaks).
        stripped_upper = _strip_one_terminator(sql).upper()
        status_messages = notices if notices is not None else []
        if stripped_upper.startswith("SET "):
            return None, None, self._apply_set(sql, status_messages)
        if stripped_upper.startswith("SHOW "):
            return self._handle_show_extended(stripped_upper)
        if _transaction_command(sql) is not None:
            return None, None, self._apply_transaction_command(sql)
        if stripped_upper.startswith("DEALLOCATE"):
            return None, None, None
        # Bug-6929 / codex-R1-F6 / Bug-6592: DISCARD/RESET via extended
        # protocol must also clear session vars (both dicts), matching the
        # simple-query handler. DISCARD ALL is a full session reset — it also
        # aborts any open explicit transaction.
        if stripped_upper.startswith("DISCARD"):
            self._reset_session_settings("all", status_messages)
            self._in_explicit_txn = False
            return None, None, None
        if stripped_upper.startswith("RESET ") or stripped_upper == "RESET":
            target = stripped_upper[6:].strip() if len(stripped_upper) > 5 else "ALL"
            self._reset_session_settings(target, status_messages)
            return None, None, None

        if self._catalogue is not None:
            if self._catalogue.references_catalogue(sql):
                try:
                    # F-001-16: offload synchronous SQLite to a worker thread so a
                    # metadata flood on one connection does not stall the loop.
                    result = await self._run_catalogue(sql)
                except CatalogueQueryError as exc:
                    return None, None, (f"Catalogue query failed: {exc}", exc.sqlstate)
                if result is not None:
                    columns, rows = result
                    # Bug-8108 F2: catalogue portals are capped too (this was the
                    # bypass — the cap was only in the router branches).
                    return self._finalize_extended_result(columns, rows)

        try:
            constant = self._try_constant_select(sql)
        except CatalogueQueryError as exc:
            return None, None, (str(exc), exc.sqlstate)
        if constant is not None:
            col_desc, rows = constant
            return self._finalize_extended_result(col_desc, rows)
        # F-001-05: a FROM-less SELECT we could not answer as literals
        # (``SELECT now()``, ``SELECT 1+1``) is evaluated by the catalogue
        # SQLite engine; if even that fails we reject with a clear error
        # rather than forwarding to the router or echoing expression text.
        if _is_constant_select_sqlglot(sql.strip().rstrip(";")):
            try:
                evaluated = await self._eval_constant_select(sql)
            except CatalogueQueryError as exc:
                return None, None, (str(exc), exc.sqlstate)
            if evaluated is not None:
                col_desc, rows = evaluated
                return self._finalize_extended_result(col_desc, rows)
            return None, None, (
                "Unsupported constant expression; the gateway can evaluate "
                "literal and simple scalar SELECTs only.",
                "0A000",
            )

        return await self._execute_governed_jdbc(sql, notices=notices, buffered_portal=True)

    async def _execute_governed_jdbc(
        self, sql: str, *, notices: list[bytes] | None, buffered_portal: bool = False,
    ) -> tuple[list | None, list | None, tuple[str, str] | None]:
        if not self._jwt_token:
            return None, None, ("Authentication required.", "28000")

        model_id, include_hidden, persona_id = self._resolve_model_id_and_variant(sql)
        if not model_id:
            return None, None, (
                "Cannot determine model for this query. "
                "Specify model_id as a connection property, or query a known model table.",
                "42P01",
            )

        inferred_kind = _client_kind_from_sql(sql, self._looker_relations, self._table_query_name)
        client_kind = self._client_kind or inferred_kind
        if client_kind in _LOOKER_CLIENT_KINDS:
            if not settings.LOOKER_GATEWAY_ENABLED:
                return None, None, (_LOOKER_DISABLED, "0A000")
            if not self._tls_active:
                return None, None, (
                    "Looker connections require TLS; configure SSL mode=require.", "08004",
                )

        relation_aliases = self._query_relation_aliases(model_id)
        relation_scopes = {
            key: (
                self._table_model_id[key],
                self._table_persona_id.get(key),
                bool(self._table_include_hidden.get(key, False)),
            )
            for name in self._extract_tables_via_sqlglot(sql)
            if (key := self._match_relation_key(name, self._table_model_id)) is not None
        }
        try:
            result = await self._run_cancellable(self._execute_admitted_query(
                model_id=model_id,
                sql=sql,
                tenant_slug=self._tenant_slug,
                jwt_token=self._jwt_token,
                include_hidden=include_hidden,
                persona_id=persona_id,
                session_vars=self._effective_session_vars(),
                client_kind=client_kind,
                jdbc_relation_scopes=relation_scopes,
                **({"relation_aliases": relation_aliases} if relation_aliases else {}),
            ))
        except asyncio.CancelledError:
            logger.info("Query cancelled by client (pid=%d)", self._pid)
            return None, None, ("Query cancelled by client request.", "57014")
        except QueryRouterError as exc:
            logger.error("Query execution error (pid=%d): %s", self._pid, exc)
            return None, None, (exc.detail, _router_error_sqlstate(exc))
        except QueryByteCeilingExceeded as exc:
            return None, None, (str(exc), "54000")
        except GatewayQueryRateLimitExceeded as exc:
            return None, None, (str(exc), "53400")
        except (SessionRevokedError, SessionAuthorityUnavailableError):
            raise
        except Exception:
            logger.exception("JDBC query execution failed (pid=%d)", self._pid)
            return None, None, ("Query execution failed inside the gateway.", "XX000")

        router_types = result.get("column_types") or {}
        columns_meta = [
            {"name": col, "type": router_types[col]} if isinstance(col, str) and router_types.get(col)
            else col
            for col in result.get("columns", [])
        ]
        authoritative = {
            idx for idx, col in enumerate(columns_meta) if isinstance(col, dict) and col.get("type")
        }
        if len(authoritative) < len(columns_meta):
            columns_meta = self._type_columns_from_catalogue(sql, columns_meta)
        columns_meta, rows_data = _apply_projection_aliases(sql, columns_meta, result.get("rows", []))
        col_desc = _parse_columns(columns_meta)
        if buffered_portal:
            err = self._portal_buffer_cap_error(len(rows_data))
            if err is not None:
                return None, None, err

        conformed, shape_err = self._conform_result_shape(
            sql, col_desc, authoritative_oids=authoritative,
        )
        if shape_err is not None:
            return None, None, shape_err
        col_names = [name for name, _ in col_desc]
        col_oids = [oid for _, oid in conformed]
        numeric_cols = self._numeric_result_columns(sql) if len(authoritative) < len(col_desc) else set()
        # Read dict rows by the executed names; the Describe labels may be
        # different. Wire formatting follows the OID at the same position.
        try:
            rows = [
                _normalize_jdbc_row(
                    row, col_names, numeric_cols, col_oids=col_oids, authoritative=authoritative,
                )
                for row in rows_data
            ]
        except catalogue_functions.CatalogueFunctionError as exc:
            return None, None, (str(exc), exc.sqlstate or "22P03")
        except (ValueError, TypeError, RecursionError):
            logger.exception("JDBC result formatting failed (pid=%d)", self._pid)
            return None, None, ("JDBC result value cannot be encoded.", "22P03")
        if notices is not None:
            if route := result.get("route_type"):
                reason = result.get("reason")
                message = f"Query route: {route}" + (f". {reason}" if reason else "")
                notices.append(proto.notice_response(message))
            if result.get("truncated"):
                limit = result.get("row_limit")
                message = "Query result was truncated"
                if limit is not None:
                    message += f" at the {limit:,}-row limit"
                notices.append(proto.notice_response(message + ".", severity="WARNING", code="01000"))
        return conformed, rows, None

    async def _log_sql(self, sql: str, source: str = "Q") -> None:
        # F-001-14: the raw statement can carry WHERE-clause literals that are
        # personal data under row-security regimes. Emit the full text only at
        # DEBUG; at INFO log a length-bounded preview with literals stripped so
        # production logs never persist user data verbatim.
        logger.debug("SQL [%s] pid=%d: %s", source, self._pid, sql)
        logger.info("SQL [%s] pid=%d: %s", source, self._pid, _redact_sql_for_log(sql))

    async def _write_rows(self, writer: asyncio.StreamWriter, rows, columns) -> None:
        """Write text-format DataRows, waiting for the client to drain them
        every ``_WRITE_DRAIN_ROWS`` rows so a result is never queued whole."""
        col_oids = [oid for _, oid in columns]
        for i, row in enumerate(rows, 1):
            writer.write(proto.data_row(row, col_oids=col_oids))
            if i % _WRITE_DRAIN_ROWS == 0:
                await writer.drain()

    async def _handle_catalogue_batch(
        self, statements: list[str], writer: asyncio.StreamWriter,
    ) -> None:
        """Answer a metadata-only multi-statement message (Bug-10541).

        As PostgreSQL does for a simple-query message: each statement's rows
        and CommandComplete in order; at the first failure an ErrorResponse and
        the rest are skipped; one ReadyForQuery at the end.
        """
        for statement in statements:
            try:
                await self._ensure_metadata(statement, writer)
                result = await self._run_catalogue(statement)
            except CatalogueQueryError as exc:
                writer.write(proto.error_response(
                    f"Catalogue query failed: {exc}", code=exc.sqlstate))
                break
            if result is None:
                # Classified as catalogue but not served: never fall through
                # to the data path inside a batch.
                writer.write(proto.error_response(
                    "Multi-statement queries may contain metadata statements "
                    "only. Submit each statement individually.",
                    severity="ERROR", code="0A000",
                ))
                break
            columns, rows = result
            writer.write(proto.row_description(columns))
            await self._write_rows(writer, rows, columns)
            writer.write(proto.command_complete(f"SELECT {len(rows)}"))
            del result, rows
            await writer.drain()  # one statement's answer queued at a time
        writer.write(self._ready_for_query())
        await writer.drain()

    async def _handle_native_reset_batch(
        self, commands: list[str], writer: asyncio.StreamWriter,
    ) -> None:
        """The finite native-client cleanup, admitted whole before mutation.

        SQL cursors, LISTEN subscriptions and advisory locks are not acquired
        by this gateway. Acknowledge their empty local state only; in particular
        CLOSE ALL must not remove named protocol statements/portals. RESET uses
        the existing session owner and never calls the router or a source.
        """
        for command in commands:
            if command == "RESET":
                messages: list[bytes] = []
                self._reset_session_settings("all", messages)
                for message in messages:
                    writer.write(message)
            elif command == "SELECT 1":
                writer.write(proto.row_description([("pg_advisory_unlock_all", 2278)]))
                writer.write(proto.data_row([""]))
            writer.write(proto.command_complete(command))
        writer.write(self._ready_for_query())
        await writer.drain()

    async def _handle_query(self, sql: str, writer: asyncio.StreamWriter) -> None:
        if not sql.strip():
            writer.write(proto.empty_query_response())
            writer.write(self._ready_for_query())
            await writer.drain()
            return

        # Bug-11031: split with the existing tokenizer FIRST. A whole-message
        # AST rejects native UNLISTEN *, hiding the batch from admission.
        # Bug-7591: refuse a mixed/unserved message before any member runs.
        # Bug-10541 (owner decision 2026-09-30, "allow metadata batches"):
        # Npgsql 6+ sends its start-up type queries as one multi-statement
        # message. A batch is answered when EVERY statement is served by the
        # catalogue imitation (which holds no model data); any other batch is
        # refused whole, as before.
        try:
            batch = _split_statements(sql)
        except sqlglot.errors.TokenError:
            batch = []  # Let the existing single-statement owner report syntax.
        if len(batch) > 1:
            cleanup = [_native_reset_command(statement) for statement in batch]
            if all(command is not None for command in cleanup):
                await self._handle_native_reset_batch(cleanup, writer)
                return
            if (
                self._catalogue is not None
                and all(self._catalogue.references_catalogue(s) for s in batch)
            ):
                await self._handle_catalogue_batch(batch, writer)
                return
            writer.write(proto.error_response(
                "Multi-statement queries are not supported by the Tessallite "
                "gateway. Submit each statement individually.",
                severity="ERROR", code="0A000",
            ))
            writer.write(self._ready_for_query())
            await writer.drain()
            return

        await self._ensure_metadata(sql, writer)
        # Handle driver housekeeping before catalogue to avoid misrouting
        # (e.g. SET session_user triggers _CATALOGUE_RE via \bsession_user\b).
        # Bug-6592 F4: normalise a trailing ``;`` so ``COMMIT;``/``DISCARD;``
        # route to the housekeeping handler instead of the catalogue path.
        stripped_upper = _strip_one_terminator(sql).upper()
        if (
            stripped_upper.startswith("SET ")
            or stripped_upper.startswith("SHOW ")
            or stripped_upper.startswith("DEALLOCATE")
            or stripped_upper.startswith("DISCARD")
            or stripped_upper.startswith("RESET ")
            or stripped_upper == "RESET"
            or _transaction_command(sql) is not None
        ):
            await self._handle_user_query(sql, writer)
            return

        if self._catalogue is not None:
            if self._catalogue.references_catalogue(sql):
                try:
                    # F-001-16: the catalogue is a synchronous in-memory SQLite
                    # engine. Offload it to a worker thread so a DBeaver metadata
                    # flood on one connection cannot block the single asyncio event
                    # loop (and thus every other connection). The SQLite connection
                    # is opened with check_same_thread=False for this.
                    result = await self._run_catalogue(sql)
                except CatalogueQueryError as exc:
                    writer.write(proto.error_response(
                        f"Catalogue query failed: {exc}", code=exc.sqlstate))
                    writer.write(self._ready_for_query())
                    await writer.drain()
                    return
                if result is not None:
                    columns, rows = result
                    writer.write(proto.row_description(columns))
                    await self._write_rows(writer, rows, columns)
                    writer.write(proto.command_complete(f"SELECT {len(rows)}"))
                    writer.write(self._ready_for_query())
                    await writer.drain()
                    return

        await self._handle_user_query(sql, writer)

    # ------------------------------------------------------------------
    # SHOW command handling (extended query protocol)
    # ------------------------------------------------------------------

    # pgJDBC and Looker Studio issue SHOW during connection setup.
    # Returning NoData causes the driver to drop the connection.
    # Bug-10539: every setting answers from the one settings owner
    # (``pg_catalogue_layout``); only SHOW's multi-word spellings map here.
    _SHOW_ALIASES: dict[str, str] = {
        "TRANSACTION ISOLATION LEVEL": "transaction_isolation",
        "SESSION AUTHORIZATION": "session_authorization",
        "TIME ZONE": "TimeZone",
    }

    @classmethod
    def _setting_name(cls, identifier: str) -> str:
        name = " ".join(cls._unquote_set_value(identifier.strip()).split())
        return cls._SHOW_ALIASES.get(name.upper(), name.casefold())

    def _handle_show_extended(
        self, stripped_upper: str,
    ) -> tuple[list | None, list | None, tuple[str, str] | None]:
        """Return the result row for SHOW <variable>."""
        name = self._setting_name(stripped_upper.removeprefix("SHOW "))
        found = self._reported_setting(name)
        if found is None:
            col_label = name.lower().replace(" ", "_")
            # Bug-10542: a custom app.* setting the session SET is shown with
            # its value; any other unknown name is the PostgreSQL error
            # (42704), as current_setting() already reports.
            session_value = getattr(self, "_session_vars_local", {}).get(
                col_label, getattr(self, "_session_vars", {}).get(col_label),
            )
            if session_value is not None:
                return [(col_label, proto.OID_TEXT)], [[session_value]], None
            if name == "all":
                # SHOW ALL is valid PostgreSQL; its full listing is not
                # imitated, so the long-standing placeholder row stays.
                return [(col_label, proto.OID_TEXT)], [[""]], None
            return None, None, (
                f'unrecognized configuration parameter "{col_label}"', "42704",
            )
        col_label, value = found
        return [(col_label, proto.OID_TEXT)], [[value]], None

    def _reported_setting(self, name: str) -> tuple[str, str] | None:
        if isinstance(self._catalogue, CatalogueDB):
            return self._catalogue.reported_setting(name)
        found = pg_setting(name)
        if found is None:
            return None
        label, value = found
        if label == "application_name":
            return label, self._application_name
        return label, self._catalogue_settings().get(label, value)

    _SET_PARAMETER = re.compile(
        r"^SET\s+(?:(?P<scope>SESSION|LOCAL)\s+)?"
        r'(?P<name>TIME\s+ZONE|\w+|"[^"]+")\s*(?:(?:=|TO\b)\s*|(?<=ZONE)\s+)'
        r"(?P<value>.+)$", re.IGNORECASE | re.DOTALL,
    )
    _FIXED_SESSION_SETTINGS = frozenset({
        "client_encoding", "datestyle", "timezone", "intervalstyle",
        "statement_timeout", "search_path", "standard_conforming_strings",
        "extra_float_digits",
    })

    def _apply_transaction_command(self, sql: str) -> tuple[str, str] | None:
        """Open or close the explicit transaction; return a refusal, if any.

        A transaction holds no data here (the gateway only reads, and each
        statement reads the current data), so its modes change nothing. It
        bounds the SET LOCAL values and the open portals (Bug-6592 F4).
        """
        tag, clauses = _transaction_command(sql)
        if clauses.get("to"):
            if self._session_vars_local:
                return (
                    "ROLLBACK TO SAVEPOINT cannot undo SET LOCAL values on the Tessallite "
                    "gateway. Use ROLLBACK to end the transaction.", "0A000",
                )
        elif tag in ("BEGIN", "START TRANSACTION"):
            self._in_explicit_txn = True
        elif tag in ("COMMIT", "ROLLBACK"):
            self._session_vars_local.clear()
            chained = bool(clauses["chain"]) and not clauses["no"]
            self._in_explicit_txn = self._in_explicit_txn and chained
        return None

    def _apply_set(
        self, sql: str, outgoing: list[bytes],
    ) -> tuple[str, str] | None:
        statement = _strip_one_terminator(sql)
        if self._SET_APP_RE.match(statement):
            return self._capture_session_var(statement)
        if _SET_TRANSACTION_RE.fullmatch(statement):
            return None  # see _apply_transaction_command: the modes change nothing
        match = self._SET_PARAMETER.fullmatch(statement)
        if match is None:
            return "This SET command is not supported by the Tessallite gateway.", "0A000"
        name = self._setting_name(match["name"])
        raw = match["value"].strip()
        if name == "application_name" and (match["scope"] or "").upper() != "LOCAL":
            try:
                tokens = sqlglot.tokenize(raw, read="postgres")
            except sqlglot.errors.TokenError:
                tokens = []
            if len(tokens) != 1 or tokens[0].start != 0 or tokens[0].end != len(raw) - 1:
                return "SET application_name requires one value.", "42601"
            value = self._startup_application_name if raw.upper() == "DEFAULT" else self._unquote_set_value(raw)
            if "\x00" in value:
                return "Application name cannot contain a zero byte.", "22023"
            if value == self._startup_application_name:
                value = self._startup_application_name
            else:
                refusal = self._session_state_refusal(
                    _setting_state_size("application_name", value), self._application_override_size(),
                )
                if refusal is not None:
                    return refusal
            self._change_application_name(value, outgoing)
            return None

        # These settings describe behaviour the gateway already implements.
        # A client may assert the effective value or reset to its fixed default.
        found = self._reported_setting(name)
        if found is None:
            return f'unrecognized configuration parameter "{name}"', "42704"
        value = self._unquote_set_value(raw).casefold()
        valid_mode = _is_transaction_mode_setting(name.lower(), value)
        if valid_mode is not None:
            # The same modes as SET TRANSACTION above: they change nothing.
            return None if valid_mode else (f'invalid value for parameter "{name}": "{value}"', "22023")
        if name.lower() in self._FIXED_SESSION_SETTINGS:
            if raw.upper() == "DEFAULT" or value == found[1].casefold():
                return None
        return f'Changing configuration parameter "{name}" is not supported by the Tessallite gateway.', "0A000"

    def _application_override_size(self) -> int:
        if self._application_name == self._startup_application_name:
            return 0
        return _setting_state_size("application_name", self._application_name)

    def _change_application_name(self, value: str, outgoing: list[bytes]) -> None:
        if value == self._application_name:
            return
        if isinstance(self._catalogue, CatalogueDB):
            self._catalogue.set_application_name(value)
        self._application_name = value
        outgoing.append(proto.parameter_status("application_name", value))

    def _reset_session_settings(self, target: str, outgoing: list[bytes]) -> None:
        if target.casefold() == "all":
            self._session_vars.clear()
            self._session_vars_local.clear()
        else:
            name = self._setting_name(target)
            if name != "application_name":
                self._session_vars.pop(name, None)
                self._session_vars_local.pop(name, None)
                return
        self._change_application_name(self._startup_application_name, outgoing)

    # Bug-6058: an optional SESSION / LOCAL qualifier may sit between ``SET``
    # and the ``app.*`` variable (``SET SESSION app.region = 'EMEA'`` /
    # ``SET LOCAL app.region = 'EMEA'``). The gateway acknowledges all three
    # with the same ``SET`` tag — so all three must be captured, otherwise a
    # parameterised filter set with the qualified form is silently lost.
    #
    # Bug-6592: the qualifier is now a CAPTURING group (group 1) so
    # ``_capture_session_var`` can route ``LOCAL`` into its own
    # transaction-scoped dict instead of sharing ``_session_vars``' connection
    # lifetime. ``group(2)`` (name) and ``group(3)`` (value) are unchanged in
    # meaning, only renumbered.
    _SET_APP_RE = re.compile(
        r"^SET\s+(?:(SESSION|LOCAL)\s+)?app\.(\w+)\s*(?:=|TO)\s*(.+)$",
        re.IGNORECASE,
    )

    def _capture_session_var(self, sql: str) -> tuple[str, str] | None:
        """Capture ``SET app.<name>``; return the refusal when the value does
        not fit the connection's retained-state allowance (nothing changes)."""
        m = self._SET_APP_RE.match(sql)
        if m:
            qualifier = (m.group(1) or "").upper()
            key = f"app.{m.group(2).lower()}"
            # Bug-1094: psql (and most drivers) terminate the statement with
            # a semicolon, so the value group can arrive as ``'RETAIL';``.
            # Strip trailing whitespace and any statement terminator BEFORE
            # unwrapping the quotes, otherwise the ``;`` is folded into the
            # captured value and no parameter ever matches it.
            raw = m.group(3).strip().rstrip(";").strip()
            value = self._unquote_set_value(raw)
            # Bug-6592: SET LOCAL is transaction-scoped — capture it
            # separately so COMMIT/ROLLBACK/DISCARD/RESET can clear it
            # without disturbing SET/SET SESSION's connection-lifetime value.
            scope = self._session_vars_local if qualifier == "LOCAL" else self._session_vars
            previous = scope.get(key)
            refusal = self._session_state_refusal(
                _setting_state_size(key, value),
                0 if previous is None else _setting_state_size(key, previous),
            )
            if refusal is not None:
                return refusal
            scope[key] = value
        return None

    def _session_state_size(self) -> int:
        """What this connection retains besides result rows: prepared
        statements, portals (bound SQL and result description) and the
        session settings. Removing the state releases its share."""
        size = sum(
            _statement_state_size(
                name, sql, len(self._statement_param_oids.get(name, ())),
                len(self._statement_declared_param_oids.get(name, ())),
                len(self._statement_result_oids.get(name, ())),
            )
            for name, sql in self._statements.items()
        )
        size += sum(_portal_state_size(name, p) for name, p in self._portals.items())
        for scope in (self._session_vars, self._session_vars_local):
            size += sum(_setting_state_size(k, v) for k, v in scope.items())
        # The startup name remains available for RESET even during an override.
        if self._startup_application_name:
            size += _setting_state_size("application_name", self._startup_application_name)
        return size + self._application_override_size()

    def _session_state_remaining(self, released: int) -> int:
        return settings.GATEWAY_JDBC_SESSION_STATE_MAX_BYTES - self._session_state_size() + released

    def _session_state_refusal(self, added: int, released: int = 0) -> tuple[str, str] | None:
        """Refuse new state (SQLSTATE 54000) that would take the connection
        past ``GATEWAY_JDBC_SESSION_STATE_MAX_BYTES``; *released* is the share
        of the state it replaces. The caller then changes nothing."""
        cap = settings.GATEWAY_JDBC_SESSION_STATE_MAX_BYTES
        remaining = self._session_state_remaining(released)
        if added <= remaining:
            return None
        needed = cap - remaining + added
        logger.warning(
            "JDBC session-state allowance exceeded (pid=%d): %d of %d bytes",
            self._pid, needed, cap,
        )
        return (
            f"This connection's prepared statements, cursors and session "
            f"settings would need {needed:,} bytes, over its {cap:,}-byte "
            f"allowance. Close prepared statements or cursors, end the "
            f"transaction or reset session settings, then retry.",
            "54000",
        )

    def _effective_session_vars(self) -> dict[str, str] | None:
        """Merge connection-lifetime and transaction-local ``SET`` captures.

        Bug-6592: ``SET LOCAL`` values live in ``_session_vars_local`` and
        must still reach the query-router as the currently-in-effect value —
        they win over a same-named ``SET``/``SET SESSION`` entry because LOCAL
        is the narrower, more specific scope. Returns ``None`` (not an empty
        dict) when nothing is set, matching every call site's prior
        ``self._session_vars or None`` shape.
        """
        if not self._session_vars_local:
            return self._session_vars or None
        if not self._session_vars:
            return dict(self._session_vars_local)
        return {**self._session_vars, **self._session_vars_local}

    @staticmethod
    def _unquote_set_value(raw: str) -> str:
        """Unwrap a quoted ``SET`` value the way the SET syntax intends.

        Bug-6416: the previous ``raw.strip("'\\"")`` stripped *every* leading
        and trailing quote character of either kind and never un-escaped an
        embedded quote, so a value like ``'it''s'`` became ``it''s`` and
        ``''x''`` lost two characters at each end. Strip exactly one matching
        outer quote pair and collapse SQL-doubled quotes (``''`` -> ``'``) back
        to a single character. An unquoted value is returned unchanged.
        """
        if len(raw) >= 2 and raw[0] in ("'", '"') and raw[-1] == raw[0]:
            quote = raw[0]
            return raw[1:-1].replace(quote + quote, quote)
        return raw

    def _try_constant_select(self, sql: str) -> tuple[list, list] | None:
        """Handle a FROM-less SELECT of literal columns locally (``SELECT 1``).

        F-001-05: only an explicit list of integer / string / NULL literals is
        answered here — each projection becomes its own typed column and any
        ``AS`` alias is honoured (``SELECT 1 AS one`` → column ``one``;
        ``SELECT 1, 2`` → two columns). Expressions the gateway cannot evaluate
        as literals (``1+1``, ``now()``) are delegated to the catalogue SQLite
        engine via ``_eval_constant_select`` rather than echoed as raw text.

        Returns (col_desc, rows) when answered locally, or None to forward /
        delegate.
        """
        stripped = sql.strip().rstrip(";").strip()
        if not re.match(r"(?i)^SELECT\s", stripped):
            return None
        try:
            parsed = sqlglot.parse_one(stripped, read="postgres")
        except Exception:
            return None
        # The literal decoder returns exactly one row. Any relational or
        # cardinality clause belongs to the scalar evaluator instead.
        if not isinstance(parsed, exp.Select) or any(
            bool(value) and key != "expressions"
            for key, value in parsed.args.items()
        ):
            return None
        if parsed.expressions:
            cols: list[tuple[str, int]] = []
            row: list[str | None] = []
            byte_ceiling = router_client._query_byte_ceiling()
            row_size = result_row_bytes(())
            for proj in parsed.expressions:
                lit = self._literal_projection(proj)
                if lit is None:
                    return None  # not a pure-literal projection → delegate
                name, oid, value = lit
                row_size += result_field_bytes(value)
                if byte_ceiling > 0 and row_size > byte_ceiling:
                    raise CatalogueQueryError(
                        f"Constant SELECT result exceeds the configured query byte ceiling ({byte_ceiling:,} bytes).",
                        "54000",
                    )
                cols.append((name, oid))
                row.append(value)
            return cols, [row]
        return None

    @staticmethod
    def _literal_projection(proj) -> tuple[str, int, str | None] | None:
        """Return (col_name, oid, text_value) for a literal projection, else None.

        A bare literal column is named ``?column?`` (PostgreSQL behaviour); an
        explicit ``AS`` alias is honoured.
        """
        if isinstance(proj, exp.Alias):
            name = proj.alias
            target = proj.this
        else:
            name = "?column?"
            target = proj
        if isinstance(target, exp.Neg) and isinstance(target.this, exp.Literal) and target.this.is_number:
            raw = "-" + target.this.this
        elif isinstance(target, exp.Literal):
            if target.is_string:
                return name, 25, target.this
            raw = target.this
        elif isinstance(target, exp.Null):
            return name, 25, None
        elif isinstance(target, exp.Boolean):
            return name, 16, "true" if target.this else "false"
        else:
            return None
        try:
            value = numeric_value(raw)
        except NumericError as exc:
            raise CatalogueQueryError(str(exc), numeric_error_sqlstate(str(exc))) from exc
        except InvalidOperation as exc:
            raise CatalogueQueryError(PG_OVERFLOW, "22003") from exc
        return name, numeric_literal_oid(raw), value

    async def _eval_constant_select(self, sql: str) -> tuple[list, list] | None:
        """Evaluate a FROM-less SELECT through the catalogue SQLite engine.

        F-001-05: expressions like ``SELECT 1+1`` or ``SELECT now()`` are real
        computations, not data. The read-only catalogue SQLite connection (with
        ``now``/``version``/``current_database`` registered) can evaluate them,
        so we forward there instead of echoing the expression text. Returns
        None when no catalogue is available or evaluation fails (the caller
        then raises a clear unsupported error rather than fabricating a value).
        """
        if self._catalogue is None:
            return None
        return await self._run_catalogue(sql, run="evaluate_constant_select")

    def _resolve_model_id_and_variant(
        self, sql: str
    ) -> tuple[Optional[str], bool, Optional[str]]:
        """Return ``(model_id, include_hidden, persona_id)`` for a user query.

        Primary path: sqlglot AST walks all Table nodes — handles CTEs,
        subqueries, and LATERAL joins correctly.
        Fallback: regex extraction — handles malformed SQL or dialect
        mismatches that sqlglot cannot parse.

        Phase 8 persona-as-catalog: each table is a ``<slug>`` base or a
        ``<slug>_<persona.slug>`` sibling. Generated LookML relations are
        exposed as ``<slug>__<table>`` technical adapters. Their metadata
        was captured by ``fetch_model_metadata`` at connection time. The
        second element is ``True`` when a persona or adapter requires hidden
        columns so the router skips the visibility cascade. The third is the
        persona_id (``None`` for the business base) forwarded to the router
        for allow-list enforcement.
        """
        # Primary: sqlglot AST — correctly handles CTEs, subqueries, LATERAL
        table_names = self._extract_tables_via_sqlglot(sql)
        if not table_names:
            # Fallback: regex — catches cases sqlglot cannot parse
            table_names = self._extract_tables_via_regex(sql)

        for table_name in table_names:
            if table_name.lower() in ("public",):
                continue
            # F-001-04: relation keys carry mixed case (e.g. ``modelx$KPIs``)
            # while unquoted identifiers were already PG-folded to lowercase by
            # the extractor. Try the exact key first, then a case-insensitive
            # match so ``modelx$KPIs`` resolves whether typed quoted or not.
            resolved_key = self._match_relation_key(table_name, self._table_model_id)
            if resolved_key is None:
                continue
            return (
                self._table_model_id[resolved_key],
                bool(self._table_include_hidden.get(resolved_key, False)),
                self._table_persona_id.get(resolved_key),
            )
        if self._model_id:
            return self._model_id, False, self._persona_id
        return None, False, None

    def _query_relation_aliases(self, model_id: str) -> dict[str, str]:
        """Transport this model's protocol names without rewriting the statement."""
        return {
            name: target for name, target in self._table_query_name.items()
            if self._table_model_id.get(name) == model_id and name != target
        }

    @staticmethod
    def _match_relation_key(table_name: str, relations: dict) -> Optional[str]:
        """Resolve *table_name* to a known relation key (exact, then case-fold)."""
        if table_name in relations:
            return table_name
        lowered = table_name.lower()
        if lowered in relations:
            return lowered
        for key in relations:
            if key.lower() == lowered:
                return key
        return None

    def _column_type_map(self, sql: str) -> dict[str, str]:
        """Map result-column names → catalogue data_type for the relation in *sql*.

        Result columns from the query-router are semantic names that match the
        catalogue column ``name`` captured at connection time. We union the
        column dicts of every relation referenced by the SQL so a single
        case-insensitive lookup can type any projected column. Returns an empty
        map when no relation resolves (constant/catalogue queries).
        """
        type_map: dict[str, str] = {}
        table_names = self._extract_tables_via_sqlglot(sql)
        if not table_names:
            table_names = self._extract_tables_via_regex(sql)
        for table_name in table_names:
            key = self._match_relation_key(table_name, self._table_columns)
            for col in self._table_columns.get(key, ()):
                name = col.get("name")
                if name:
                    type_map[str(name).lower()] = str(col.get("data_type") or "text")
        return type_map

    def _numeric_result_columns(self, sql: str) -> set[str]:
        """Lowercased result-column names whose CATALOGUE type is numeric.

        Bug-6054 (F-001-17): drives per-column value normalisation. This uses
        the true catalogue type (via ``_column_type_map``) rather than the wire
        OID, so a computed aggregate downgraded to a TEXT wire OID by Bug-5186
        is still recognised as numeric for VALUE reshaping (preserving the
        Bug-5383 aggregate-formatting fix) while genuine TEXT columns are not.

        Bug-6807: the map is keyed on CATALOGUE column names, so a custom alias
        that matches no catalogue column was not "numeric" and skipped Bug-5383's
        normalisation entirely — ``SUM(revenue) AS total_rev`` handed the router's
        ``1.0E+5`` straight to the client as text, while the identically-computed
        ``SUM(revenue) AS revenue`` (alias colliding with a catalogue column) was
        normalised to ``100000``. The alias is added when the expression it wraps
        reads a catalogue-numeric column, so the formatting no longer depends on
        what the user happened to call the column.
        """
        if self._is_kpi_table_query(sql):
            # The existing Describe/conform owner already knows the result's
            # type after casts and derived scopes. Catalogue names must not
            # turn an explicitly textual KPI result back into a number.
            derived = self._projected_result_shape(sql)
            if derived is not None:
                numeric_oids = {
                    proto.OID_INT2, proto.OID_INT4, proto.OID_INT8,
                    proto.OID_FLOAT4, proto.OID_FLOAT8, proto.OID_NUMERIC,
                }
                return {name.lower() for name, oid in derived[0] if oid in numeric_oids}
        numeric = {
            name for name, type_str in self._column_type_map(sql).items()
            if _is_numeric_catalogue_type(type_str)
        }
        numeric |= self._numeric_computed_aliases(sql, numeric)
        return numeric

    def _numeric_computed_projections(
        self, sql: str, type_map: dict[str, str]
    ) -> set[str]:
        """Output names of the computed projections in *sql* that are numeric.

        Bug-10297: the single typing rule for a computed column, shared by
        Describe (``_projected_result_shape``) and Execute
        (``_type_columns_from_catalogue``) so the two cannot disagree.
        """
        catalogue_numeric = {
            name for name, type_str in type_map.items()
            if _is_numeric_catalogue_type(type_str)
        }
        return self._numeric_computed_aliases(sql, catalogue_numeric)

    @staticmethod
    def _numeric_computed_aliases(sql: str, numeric_columns: set[str]) -> set[str]:
        """Return aliases whose expression is provably numeric.

        Bug-6807: checking only the referenced catalogue columns marked text
        expressions such as ``CONCAT(CAST(revenue AS TEXT), 'E+5')`` as numeric
        and rewrote a user-visible label.  The whitelist below admits only
        numeric aggregates, date-part extraction, numeric casts, literals,
        and arithmetic over those values; unknown functions and text-producing
        casts remain text.
        """
        try:
            parsed = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return set()
        if not isinstance(parsed, exp.Select):
            return set()
        from shared.semantic.mathematical_functions import mathematical_function_name, mathematical_function_names

        numeric_ops = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.IntDiv, exp.Mod, exp.Neg)
        numeric_cast_types = {
            "BIGDECIMAL", "BIGINT", "BIGNUM", "BIGSERIAL", "DECIMAL",
            "DECIMAL32", "DECIMAL64", "DECIMAL128", "DECIMAL256", "DECFLOAT",
            "DOUBLE", "FLOAT", "INT", "INT128", "INT256", "INT4MULTIRANGE",
            "INT8MULTIRANGE", "INT4RANGE", "INT8RANGE", "INTEGER", "MONEY",
            "NUMERIC", "NUMBER", "SERIAL", "SMALLINT", "SMALLMONEY",
            "SMALLSERIAL", "TINYINT", "UBIGINT", "UDECIMAL", "UDOUBLE",
            "UINT", "UINT128", "UINT256", "UMEDIUMINT", "USMALLINT",
            "UTINYINT",
        }

        def _is_numeric_expression(node: exp.Expression) -> bool:
            if isinstance(node, exp.Column):
                return node.name.lower() in numeric_columns
            if isinstance(node, exp.Literal):
                return not node.is_string
            if isinstance(node, exp.Null):
                return True
            if isinstance(node, exp.Paren):
                return _is_numeric_expression(node.this)
            if isinstance(node, exp.Cast):
                target = node.args.get("to")
                dtype = getattr(getattr(target, "this", None), "value", None)
                if dtype is None:
                    dtype = str(getattr(target, "this", "")).upper().split(".")[-1]
                return str(dtype).upper() in numeric_cast_types and _is_numeric_expression(
                    node.this
                )
            if isinstance(node, exp.Count):
                # COUNT is numeric regardless of the type it counts.
                return True
            if isinstance(node, exp.Extract):
                # PostgreSQL EXTRACT is numeric, including when its input is
                # a date column rather than a catalogue-numeric column.
                return True
            if isinstance(node, exp.AggFunc):
                argument = node.this
                return argument is not None and _is_numeric_expression(argument)
            if isinstance(node, exp.Coalesce):
                # COALESCE preserves the numeric result only when every
                # fallback is numeric too.  In particular, do not let a
                # text fallback turn a numeric source into a normalised
                # label (Bug-6807 / Bug-9508).
                return (
                    node.this is not None
                    and _is_numeric_expression(node.this)
                    and all(
                        _is_numeric_expression(value)
                        for value in node.expressions
                    )
                )
            if isinstance(node, exp.Round):
                # sqlglot stores ROUND's optional precision in ``decimals``
                # rather than ``expressions``.  It is numeric-preserving when
                # both the value and that precision are numeric.
                decimals = node.args.get("decimals")
                return (
                    node.this is not None
                    and _is_numeric_expression(node.this)
                    and (
                        decimals is None or _is_numeric_expression(decimals)
                    )
                )
            if isinstance(node, exp.Abs):
                return node.this is not None and _is_numeric_expression(node.this)
            if isinstance(node, exp.Func) and mathematical_function_name(node) in mathematical_function_names():
                return True
            if isinstance(node, numeric_ops):
                if isinstance(node, exp.Neg):
                    return _is_numeric_expression(node.this)
                return (
                    _is_numeric_expression(node.this)
                    and _is_numeric_expression(node.expression)
                )
            return False

        out: set[str] = set()
        for proj in parsed.expressions:
            if not isinstance(proj, exp.Alias):
                # An unaliased function result takes the function's name as
                # its column name (``SELECT COUNT(*)`` -> ``count``); without
                # this, its ``1.0E+5`` reached the client verbatim.
                if isinstance(proj, exp.Func) and _is_numeric_expression(proj):
                    out.add(proj.sql_name().lower())
                continue
            inner = proj.this
            if isinstance(inner, exp.Column):
                continue  # a plain rename — already typed from the catalogue
            alias = (proj.alias or "").lower()
            if not alias:
                continue
            if _is_numeric_expression(inner):
                out.add(alias)
        return out

    def _type_columns_from_catalogue(
        self, sql: str, columns_meta: list
    ) -> list[dict]:
        """Promote name-only router columns to ``{name, type}`` dicts.

        F-001-02: the query-router emits column *names* only. We attach the
        real catalogue ``data_type`` for each result column so the JDBC
        RowDescription advertises numeric / int / date OIDs instead of TEXT —
        clients (DBeaver grids, pandas, Tableau) then sort and aggregate
        correctly. Columns absent from the catalogue (computed aliases) stay
        text. The router already typing a column (dict form) is preserved.

        Bug-5186: a computed/expression output column (e.g.
        ``SUM(revenue) AS revenue``) must NOT inherit the catalogue type of a
        same-named model column. Only bare column references are typed from
        the catalogue; computed projections stay text.

        Bug-10297: a computed projection that is provably numeric (COUNT, SUM
        of a numeric field, numeric arithmetic or cast) is typed ``numeric``,
        never the catalogue type of a same-named column.
        """
        type_map = self._column_type_map(sql)
        computed_aliases = self._computed_projection_aliases(sql)
        numeric_computed = self._numeric_computed_projections(sql, type_map)
        typed: list[dict] = []
        for col in columns_meta:
            if isinstance(col, dict):
                typed.append(col)
                continue
            name = str(col)
            if name.lower() in numeric_computed:
                typed.append({"name": name, "type": "numeric"})
            # Bug-5186: if this result column comes from a computed expression
            # (aggregate, function, arithmetic) aliased to a name that happens
            # to match a catalogue column, do NOT inherit the catalogue type.
            elif name.lower() in computed_aliases:
                typed.append({"name": name, "type": "text"})
            else:
                typed.append({"name": name, "type": type_map.get(name.lower(), "text")})
        return typed

    @staticmethod
    def _computed_projection_aliases(sql: str) -> set[str]:
        """Return lowercased names of projections that are computed expressions.

        Bug-5186: a projection is "computed" when its output name comes from an
        Alias wrapping a non-Column expression (aggregate, function, arithmetic,
        CASE, etc.). A bare ``Column`` reference or a ``Column AS alias`` is NOT
        computed — those correctly map to the catalogue type. Star projections
        are also non-computed.
        """
        try:
            parsed = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return set()
        if not isinstance(parsed, exp.Select):
            return set()
        computed: set[str] = set()
        for proj in parsed.expressions:
            if isinstance(proj, exp.Star):
                continue
            if isinstance(proj, exp.Column):
                # Bare column reference — not computed.
                continue
            if isinstance(proj, exp.Alias):
                inner = proj.this
                if isinstance(inner, exp.Column):
                    # ``column AS alias`` — the alias is just a rename of a
                    # direct column, so its catalogue type is still correct.
                    continue
                # The alias wraps a computed expression (SUM, CASE, etc.).
                computed.add(proj.alias.lower())
            # An unaliased non-Column, non-Star expression (e.g. ``1+1``)
            # would get a generated name from the router; it won't match any
            # catalogue column in practice, but we skip it safely.
        return computed





    def _is_kpi_table_query(self, sql: str) -> bool:
        """True when *sql* targets a ``<model>$KPIs`` virtual table."""
        for name in self._extract_tables_via_sqlglot(sql) or self._extract_tables_via_regex(sql):
            if name.lower().endswith("$kpis"):
                return True
        return False


    def _projected_result_shape(
        self, sql: str
    ) -> tuple[list[tuple[str, int]], set[int]] | None:
        """The ``(name, type-OID)`` list the gateway will serve for *sql*.

        THE single derivation of a SELECT's result shape, used by BOTH the
        pre-execution Describe (``_describe_columns_metadata_only``) and the
        post-execution conform step (``_conform_result_shape``) so the shape a
        client is TOLD can never diverge from the shape it is SENT.

        Bug-6776 filed that divergence as a hazard; it is a proven one. A client
        decodes DataRows with the DESCRIBED type OID while ``proto.data_row``
        encodes with the EXECUTED one, so a mismatch does not error — it hands
        back corrupted values (an INT4 described as TEXT arrives as the four
        raw big-endian bytes). Deriving both sides from this one function is
        what removes the divergence, rather than documenting it.

        Returns ``(shape, computed_positions)`` where *computed_positions* holds
        the indexes whose output name the gateway derived for a computed
        projection (an aggregate, function, arithmetic or CASE) rather than
        reading it off a catalogue column. Returns ``None`` when the shape
        cannot be derived from metadata alone — the caller then leaves the
        executed result authoritative.

        Scope: relations whose columns are known from the connection
        catalogue, including derived scopes. F-001-01 still holds: nothing
        here executes the query or substitutes a parameter.
        """
        try:
            parsed = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return None
        if isinstance(parsed, exp.SetOperation):
            return self._nested_result_shape(sql)
        if parsed is None or not isinstance(parsed, exp.Select):
            return None
        # Bug-10296: a derived table or CTE is typed by scope resolution
        # rather than answered with NoData, which tells the client the
        # statement returns no rows.
        if parsed.find(exp.Subquery) or parsed.find(exp.With) or parsed.find(exp.Join):
            return self._nested_result_shape(sql)
        tables = [t for t in parsed.find_all(exp.Table)]
        if len(tables) != 1:
            return None
        type_map = self._column_type_map(sql)
        if not type_map:
            return None
        kpi_result_types = None
        if self._is_kpi_table_query(sql):
            kpi_result_types = infer_kpi_query_output_types(
                sql,
                [{"name": name, "data_type": data_type} for name, data_type in type_map.items()],
            )
        projections = parsed.expressions
        if not projections:
            return None
        numeric_computed = self._numeric_computed_projections(sql, type_map)
        inferred = self._nested_result_shape(sql)
        resolved: list[tuple[str, int]] = []
        computed: set[int] = set()
        for proj in projections:
            # Bug-9433: ``SELECT *`` expands to the relation's catalogue columns
            # in catalogue order — the same list ``_column_type_map`` types the
            # executed result from. Answering NoData for it (the pre-fix
            # behaviour) told every prepared-statement client that the most
            # common BI query shape returns no columns at all.
            if isinstance(proj, exp.Star) or (
                isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star)
            ):
                star_columns = self._relation_columns_in_order(sql)
                if not star_columns:
                    return None
                for name, oid in star_columns:
                    position = len(resolved)
                    if kpi_result_types is not None and position < len(kpi_result_types):
                        oid = _map_type_oid(kpi_result_types[position][1])
                    resolved.append((name, oid))
                continue
            col = proj if isinstance(proj, exp.Column) else None
            if col is None and isinstance(proj, exp.Alias) and isinstance(proj.this, exp.Column):
                col = proj.this
            if col is not None:
                name = col.name
                # Bug-10618: a column the relation does not advertise (a
                # hidden field named explicitly, which the router still
                # binds) is typed TEXT, the same rule the executed result
                # uses (``_type_columns_from_catalogue``). Answering NoData
                # here told the client the statement returns no columns.
                type_str = type_map.get(name.lower(), "text")
                out_name = proj.alias_or_name or name
                position = len(resolved)
                if kpi_result_types is not None and position < len(kpi_result_types):
                    type_str = kpi_result_types[position][1]
                resolved.append((out_name, _map_type_oid(type_str)))
                continue
            # Bug-9433: a computed projection (COUNT/SUM/CASE/arithmetic). Its
            # ARITY is unambiguous. Bug-13239: reuse scoped type inference for
            # computed values; the existing numeric rule remains a fallback.
            # Unproven types stay TEXT (Bug-5186).
            out_name = _computed_projection_output_name(proj, sql)
            if not out_name:
                return None
            computed.add(len(resolved))
            position = len(resolved)
            result_oid = (
                proto.OID_NUMERIC if out_name.lower() in numeric_computed else proto.OID_TEXT
            )
            if inferred is not None and position < len(inferred[0]):
                inferred_oid = inferred[0][position][1]
                temporal_subtraction = any(
                    all(
                        isinstance(operand, exp.Column)
                        and _map_type_oid(type_map.get(operand.name.lower(), "text"))
                        in (proto.OID_DATE, proto.OID_TIMESTAMP, proto.OID_TIMESTAMPTZ)
                        for operand in (sub.this, sub.expression)
                    )
                    for sub in proj.find_all(exp.Sub)
                )
                if inferred_oid != proto.OID_TEXT or temporal_subtraction:
                    result_oid = inferred_oid
            if kpi_result_types is not None and position < len(kpi_result_types):
                result_oid = _map_type_oid(kpi_result_types[position][1])
            resolved.append((out_name, result_oid))
        return resolved, computed

    def _nested_result_shape(
        self, sql: str
    ) -> tuple[list[tuple[str, int]], set[int]] | None:
        """Infer computed and derived result types from the known catalogue.

        Every base relation must be a catalogue relation. sqlglot resolves the
        scopes (CTE and derived-table columns, ``*`` expansion) against the
        catalogue and infers each output's type. Numeric outputs use NUMERIC;
        other proven types retain their wire type. Output names follow the
        flat rule (``_computed_projection_output_name``); a position that is not
        a plain column is marked computed so ``_conform_result_shape`` may
        relabel the connector's name for it. Returns ``None`` when a relation
        is unknown or a column does not resolve.
        """
        from sqlglot.lineage import to_node
        from sqlglot.optimizer.annotate_types import annotate_types
        from sqlglot.optimizer.qualify import qualify
        from sqlglot.optimizer.scope import build_scope, traverse_scope
        from sqlglot.schema import MappingSchema
        from sqlglot.dialects.dialect import Dialect

        try:
            tree = sqlglot.parse_one(sql, read="postgres")
            cte_names = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
            schema: dict[str, dict[str, str]] = {}
            visible: dict[str, set[str]] = {}
            spelling: dict[str, str] = {}
            for table in tree.find_all(exp.Table):
                relation = self._table_reference_name(table)
                name = relation.lower()
                if name in cte_names:
                    continue
                key = self._match_relation_key(relation, self._table_columns)
                cols = self._table_columns.get(key)
                if not cols:
                    return None
                if isinstance(table.this, exp.Parameter):
                    table.set("this", exp.to_identifier(name, quoted=True))
                table.set("db", None)
                table.set("catalog", None)
                # This schema is for PostgreSQL inference; use the same
                # advertised types as a direct projection of the model.
                schema[name] = {
                    str(c["name"]).lower(): _TYPE_OID_TO_NAME[_map_type_oid(c.get("data_type"))]
                    for c in cols if c.get("name")
                }
                visible[name] = {
                    str(c["name"]).lower() for c in cols
                    if c.get("name") and c.get("is_star_column", True)
                }
                spelling.update({str(c["name"]).lower(): str(c["name"]) for c in cols if c.get("name")})
            if not schema:
                return None
            # SQLGlot's MappingSchema keeps star enumeration limited to the
            # catalogue's advertised columns while allowing explicit hidden
            # references to receive the same TEXT type as Execute. Add those
            # references to the schema for qualification, and keep the
            # original per-table column names in `visible` for every scope.
            for scope in traverse_scope(tree):
                selected_sources = scope.selected_sources
                direct_sources = {
                    alias.lower(): source
                    for alias, (_node, source) in selected_sources.items()
                    if isinstance(source, exp.Table)
                }
                for col in scope.columns:
                    if not col.name or isinstance(col.this, exp.Star):
                        continue
                    cname = col.name.lower()
                    qualifier = col.table.lower() if col.table else ""
                    targets: list[str] = []
                    if qualifier:
                        source = direct_sources.get(qualifier)
                        if source is not None:
                            targets.append(source.name.lower())
                    elif (
                        not scope.can_be_correlated
                        and len(selected_sources) == 1
                        and len(direct_sources) == 1
                    ):
                        targets.append(next(iter(direct_sources.values())).name.lower())
                    for base in targets:
                        if base in schema and cname not in schema[base]:
                            schema[base][cname] = "text"
                            spelling.setdefault(cname, col.name)
            mapping_schema = MappingSchema(
                schema=schema,
                visible=visible,
                dialect="postgres",
                normalize=False,
            )
            # One copy of the whole statement: a column name can depend on it.
            original = tree.copy().selects
            # Quoted names are case-sensitive to the resolver ("modely$KPIs",
            # "Total_Value_ytd") while the schema is keyed in lower case, so a
            # BI client that quotes everything never resolved. Types only are
            # derived here; output names come from the original projection or
            # the catalogue's own spelling below.
            for ident in tree.find_all(exp.Identifier):
                ident.set("this", str(ident.this).lower())
                ident.set("quoted", False)
            qualified = qualify(
                tree, schema=mapping_schema, dialect="postgres",
                validate_qualify_columns=True, quote_identifiers=False,
            )
            # SQLGlot 30.8 leaves ranking types unknown. Their PostgreSQL
            # result types do not depend on the values being ordered.
            metadata = dict(Dialect.get_or_raise("postgres").EXPRESSION_METADATA)
            for node in (exp.RowNumber, exp.Rank, exp.DenseRank, exp.Ntile):
                metadata[node] = {"returns": exp.DataType.Type.BIGINT}
            for node in (exp.PercentRank, exp.CumeDist):
                metadata[node] = {"returns": exp.DataType.Type.DOUBLE}
            for node in (exp.Lag, exp.Lead, exp.NthValue):
                metadata[node] = {
                    "annotator": lambda annotator, expression: annotator._annotate_unary(expression),
                }
            # SQLGlot 30.8 annotates PostgreSQL CURRENT_TIME as TIME, but
            # PostgreSQL returns TIMETZ. The inferred projection type drives
            # both Describe and the executed DataRow's wire encoding.
            metadata[exp.CurrentTime] = {"returns": exp.DataType.Type.TIMETZ}

            def annotate_date_trunc(annotator, node):
                # PostgreSQL promotes DATE to timestamptz for date_trunc;
                # timestamp inputs retain their timezone distinction.
                annotator._annotate_unary(node)
                value_type = node.this.type
                if value_type and value_type.is_type(
                    exp.DataType.Type.DATE, exp.DataType.Type.TIMESTAMPTZ,
                ):
                    annotator._set_type(node, exp.DataType.Type.TIMESTAMPTZ)

            def annotate_within_group(annotator, node):
                # PERCENTILE_DISC and MODE return one of the ordered values;
                # PERCENTILE_CONT interpolates to double precision. An array
                # of fractions returns an array, whose type stays unproven.
                function, ordered = node.this, node.expression.expressions
                value_type = ordered[0].this.type if len(ordered) == 1 else None
                kind = None
                if value_type is not None and not isinstance(function.this, exp.Array):
                    if isinstance(function, (exp.PercentileDisc, exp.Mode)):
                        kind = value_type.copy()
                    elif isinstance(function, exp.PercentileCont) and value_type.is_type(
                        *exp.DataType.NUMERIC_TYPES,
                    ):
                        kind = exp.DataType.Type.DOUBLE
                annotator._set_type(node, kind)

            metadata[exp.WithinGroup] = {"annotator": annotate_within_group}
            metadata[exp.DateTrunc] = {"annotator": annotate_date_trunc}
            metadata[exp.TimestampTrunc] = {"annotator": annotate_date_trunc}
            annotate_types(
                qualified, schema=mapping_schema, dialect="postgres",
                expression_metadata=metadata,
            )
        except Exception:
            return None
        def is_temporal_subtraction(sub: exp.Sub) -> bool:
            return (
                sub.this.type is not None
                and sub.expression.type is not None
                and sub.this.type.is_type(
                    exp.DataType.Type.DATE, exp.DataType.Type.TIMESTAMP,
                    exp.DataType.Type.TIMESTAMPTZ,
                )
                and sub.expression.type.is_type(
                    exp.DataType.Type.DATE, exp.DataType.Type.TIMESTAMP,
                    exp.DataType.Type.TIMESTAMPTZ,
                )
            )

        temporal_subtraction = any(
            is_temporal_subtraction(sub) for sub in qualified.find_all(exp.Sub)
        )
        # Follow each output through CTEs and derived tables; WHERE expressions
        # are outside that output lineage and must not change its wire type.
        lineage_scope = build_scope(qualified) if temporal_subtraction else None
        set_operations = list(qualified.find_all(exp.SetOperation))
        kpi_result_types = None
        if self._is_kpi_table_query(sql):
            type_map = self._column_type_map(sql)
            kpi_result_types = infer_kpi_query_output_types(
                sql, [{"name": name, "data_type": kind} for name, kind in type_map.items()],
            )
            if kpi_result_types is None:
                return None
        selects = qualified.selects
        has_star = any(
            isinstance(p, exp.Star)
            or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star))
            for p in original
        )
        if not has_star and len(selects) != len(original):
            return None
        resolved: list[tuple[str, int]] = []
        computed: set[int] = set()
        for idx, sel in enumerate(selects):
            proj = None if has_star else original[idx]
            plain = proj is None or isinstance(proj, exp.Column) or (
                isinstance(proj, exp.Alias) and isinstance(proj.this, exp.Column)
            )
            if plain:
                name = (
                    spelling.get(sel.alias_or_name.lower(), sel.alias_or_name)
                    if proj is None else proj.alias_or_name
                )
                if has_star and name.startswith("_col_"):
                    # An unnamed expression inside the star: its served name
                    # is the connector's, which cannot be derived here.
                    return None
            else:
                name = _computed_projection_output_name(proj, sql)
                computed.add(idx)
            if not name:
                return None
            # SQLGlot's broad numeric annotations do not match every
            # PostgreSQL result (notably EXTRACT and decimal arithmetic).
            # COUNT itself has the fixed PostgreSQL bigint result type.
            # FILTER and OVER do not change the type of the call they wrap.
            source_projection = original[idx] if not has_star else None
            while isinstance(source_projection, (exp.Alias, exp.Paren, exp.Filter, exp.Window)):
                source_projection = source_projection.this
            if isinstance(source_projection, exp.Count):
                oid = proto.OID_INT8
            elif sel.type is not None and sel.type.is_type(*exp.DataType.NUMERIC_TYPES):
                oid = proto.OID_NUMERIC
            else:
                oid = (
                    _map_type_oid(sel.type.sql(dialect="postgres"))
                    if sel.type is not None else proto.OID_TEXT
                )
            conflicting_set_type = any(
                idx < len(node.left.selects)
                and idx < len(node.right.selects)
                and node.left.selects[idx].type is not None
                and node.right.selects[idx].type is not None
                and node.left.selects[idx].type.this != node.right.selects[idx].type.this
                for node in set_operations
            )
            if oid in (proto.OID_DATE, proto.OID_TIMESTAMP, proto.OID_TIMESTAMPTZ) and (
                conflicting_set_type
                or (
                    lineage_scope is not None
                    and any(
                        is_temporal_subtraction(sub)
                        for node in to_node(idx, lineage_scope, "postgres").walk()
                        for sub in node.expression.find_all(exp.Sub)
                    )
                )
            ):
                oid = proto.OID_TEXT
            if kpi_result_types is not None:
                oid = _map_type_oid(kpi_result_types[idx][1])
            resolved.append((name, oid))
        return resolved, computed

    def _relation_columns_in_order(self, sql: str) -> list[tuple[str, int]]:
        """Catalogue columns of the single relation in *sql*, in catalogue order.

        Backs the ``SELECT *`` expansion above. Returns ``[]`` when the relation
        is unknown or carries no columns, so the caller falls back to letting
        the executed result describe itself.
        """
        table_names = self._extract_tables_via_sqlglot(sql)
        if not table_names:
            table_names = self._extract_tables_via_regex(sql)
        for table_name in table_names:
            key = self._match_relation_key(table_name, self._table_columns)
            out = [
                (str(col.get("name")), _map_type_oid(str(col.get("data_type") or "text")))
                for col in self._table_columns.get(key, ())
                if col.get("name") and col.get("is_star_column", True)
            ]
            if out:
                return out
        return []

    async def _describe_columns_for_client(
        self, sql: str, param_oids: list[int] | None = None,
    ) -> list[tuple[str, int]] | None:
        """Describe seam: revalidate CLS before ENUMERATING a field list.

        Bug-9116: ``self._table_columns`` is captured at connection time, and by
        design the Describe/typing side channel never revalidated it — only the
        two execute seams did, and SOL-LAT-001 narrowed those to catalogue
        queries. The registry's own reasoning for accepting that window was that
        Describe "answers ONLY explicit projections ... so it cannot leak a
        restricted column NAME the client did not already type".

        Bug-9433's ``SELECT *`` expansion removes that property: a star Describe
        ENUMERATES the connection-time field list, which after a mid-session CLS
        tightening could echo a name that is now restricted. So the enumerating
        case — and only that case — revalidates first, exactly as a catalogue
        query does. An explicit projection keeps its documented connection-time
        typing and pays nothing, and ordinary query DISPATCH is untouched, so
        SOL-LAT-001's hot path is preserved.

        ``_refresh_catalogue_if_stale`` reassigns ``self._table_columns``, so
        the derivation below reads the revalidated set.
        """
        if (
            not self._lazy_catalogue and self._catalogue is not None
            and _projection_has_star(sql) and _statement_needs_metadata(sql)
        ):
            if not await self._refresh_catalogue_if_stale():
                self._refuse_unrefreshable_catalogue()
        described = self._describe_columns_metadata_only(sql)
        if described is None:
            described = await self._describe_local_statement(sql, param_oids)
        return described

    async def _describe_local_statement(
        self, sql: str, param_oids: list[int] | None = None,
    ) -> list[tuple[str, int]] | None:
        """Describe a statement the gateway answers itself (Bug-10535).

        A FROM-less SELECT (``SELECT 1``, ``SELECT version()``), a ``SHOW`` and
        a catalogue query are answered locally, read-only, with no router call.
        Their statement Describe answered NoData while Execute sent a row, so
        asyncpg (which trusts the statement description) failed "the number of
        columns in the result row (1) is different from what was described
        (0)". A catalogue query is described by the catalogue from the
        columns of the statement Execute will run, without reading its rows; a
        FROM-less SELECT or SHOW by the same local evaluation Execute performs,
        so the two cannot disagree. Model queries and side-effecting commands
        are not run here. A parameterised FROM-less SELECT is shaped by
        ``_parameter_result_shape`` (Bug-10614). A parameterised catalogue
        query is shaped by ``_catalogue_parameter_shape``, which describes it
        on the local catalogue with typed NULL stand-ins and does not call the
        query router. A statement stopped (57014) or refused for its size
        (54000) raises ``CatalogueQueryError``.
        """
        stripped = _strip_one_terminator(sql)
        upper = stripped.upper()
        local_with = re.match(r"WITH\b", upper) and _is_constant_select_sqlglot(stripped)
        if not (local_with or upper.startswith("SELECT") or upper.startswith("SHOW ") or re.match(r"VALUES\b", upper)):
            return None
        if _count_param_placeholders(stripped):
            # Bug-10614 covers FROM-less parameter SELECT. A catalogue query
            # such as ``SELECT count(*) FROM information_schema.tables WHERE
            # table_name = $1`` also returns a column; sending it through the
            # FROM-less helper yields None and Describe answers NoData, which
            # asyncpg then rejects when Execute returns the column.
            shape = await self._parameter_result_shape(stripped, param_oids)
            if shape is not None:
                return shape
            return await self._catalogue_parameter_shape(stripped, param_oids)
        if _is_side_effecting_housekeeping(stripped):
            return None
        references = getattr(self._catalogue, "references_catalogue", None)
        if not upper.startswith("SHOW ") and references is not None and references(stripped):
            # A catalogue statement is described from its columns; its rows
            # are not read. Its failure is the statement's error, as Execute
            # would report it.
            columns = await self._run_catalogue(stripped, run="describe")
            return list(columns) if columns else None
        if not (local_with or upper.startswith("SHOW ") or not _statement_needs_metadata(stripped)):
            return None
        try:
            columns, _rows, err = await self._execute_for_extended(stripped)
        except (SessionRevokedError, SessionAuthorityUnavailableError):
            raise
        except Exception as exc:
            logger.debug("Local Describe failed (pid=%d): %s", self._pid, exc)
            return None
        _raise_statement_stop(err)
        if err is not None or not columns:
            return None
        return list(columns)


    async def _catalogue_parameter_shape(
        self, sql: str, param_oids: list[int] | None,
    ) -> list[tuple[str, int]] | None:
        """Column shape of a parameterised catalogue SELECT.

        Describe runs before Bind, so the bound value is not available. Each
        ``$N`` is replaced with a typed NULL and the statement's columns are
        read from the local catalogue only, without its rows. A query the
        catalogue does not answer stays undescribed rather than being sent to
        the query router. An undefined relation, column or function, a stop,
        or a resource refusal is reported as a statement error; a failure the
        NULL stand-ins could cause leaves the statement undescribed. Model SQL
        is not handled here.
        """
        catalogue = self._catalogue
        if catalogue is None or not catalogue.references_catalogue(sql):
            return None
        stand_in = _replace_parameters_with_null(sql, param_oids)
        if stand_in is None or _count_param_placeholders(stand_in):
            return None
        if not catalogue.references_catalogue(stand_in):
            return None
        try:
            columns = await self._run_catalogue(stand_in, run="describe")
        except CatalogueQueryError as exc:
            if exc.sqlstate in _CATALOGUE_OBJECT_SQLSTATES | _STATEMENT_STOP_SQLSTATES:
                raise
            return None
        except Exception as exc:
            logger.debug("Catalogue parameter shape failed (pid=%d): %s", self._pid, exc)
            return None
        return list(columns) if columns else None

    async def _parameter_result_shape(
        self, sql: str, param_oids: list[int] | None,
    ) -> list[tuple[str, int]] | None:
        """Result shape of a FROM-less SELECT with parameters (Bug-10614).

        ``SELECT $1`` and ``SELECT 1 + $1`` are answered locally, with no
        router call. The shape is the local answer of the same statement with
        each parameter replaced by a NULL of its declared type (or untyped), so
        it does not depend on the bound values. Execute serves its row in this
        shape (``_conform_parameter_shape``); Describe reports it.
        """
        stand_in = _parameter_stand_in_sql(sql, param_oids)
        if stand_in is None:
            return None
        try:
            columns, _rows, err = await self._execute_for_extended(stand_in)
        except (SessionRevokedError, SessionAuthorityUnavailableError):
            raise
        except Exception as exc:
            logger.debug("Parameter shape failed (pid=%d): %s", self._pid, exc)
            return None
        _raise_statement_stop(err)
        if err is not None or not columns:
            return None
        return list(columns)

    async def _conform_parameter_shape(
        self, portal: dict,
    ) -> tuple[list[tuple[str, int]] | None, tuple[str, str] | None]:
        """Serve a bound FROM-less parameter SELECT in its described shape.

        Bug-10614: the bound statement types each value by its spelling
        (``SELECT 5`` is an integer, ``SELECT 'abc'`` text), while Describe
        reported the parameter's declared or inferred type. The executed row is
        served with the described columns so the client decodes it with the
        types it was told. A different column count fails closed (Bug-6776).
        """
        cols = portal["cols"]
        source_sql = portal.get("param_sql")
        if cols is None or not source_sql:
            return cols, None
        try:
            shape = await self._parameter_result_shape(source_sql, portal.get("param_oids"))
        except CatalogueQueryError as exc:
            return None, (str(exc), exc.sqlstate)
        if shape is None:
            return cols, None
        if len(shape) != len(cols):
            return None, (
                f"The gateway described this statement as returning {len(shape)} "
                f"column(s) but the result carries {len(cols)}. Re-prepare the "
                "statement.",
                "42601",
            )
        return shape, None

    def _describe_columns_metadata_only(
        self, sql: str
    ) -> list[tuple[str, int]] | None:
        """Resolve RowDescription columns without executing (F-001-01).

        Used for a Describe that arrives before Bind: we must never run a
        NULL-substituted probe query. Delegates to ``_projected_result_shape``
        so the advertised shape is derived by the SAME function that conforms
        the executed shape, and returns ``None`` (caller answers NoData) only
        when the shape genuinely cannot be derived.

        Bug-9433: answering NoData for a SELECT is a protocol lie — NoData means
        "this statement returns no rows", so asyncpg (and any driver that treats
        the statement description as authoritative) records zero result columns
        and then fails with ``ProtocolError: the number of columns in the result
        row (N) is different from what was described (0)``. That is why an
        aggregate — and ``SELECT *`` — could not be served over the extended
        protocol at all.
        """
        derived = self._projected_result_shape(sql)
        if derived is None:
            return None
        shape, _computed = derived
        return shape or None

    def _conform_result_shape(
        self, sql: str, col_desc: list[tuple[str, int]], *,
        authoritative_oids: set[int] | frozenset[int] = frozenset(),
    ) -> tuple[list[tuple[str, int]] | None, tuple[str, str] | None]:
        """Reconcile an executed result against the shape Describe advertises.

        Returns ``(shape_to_serve, error)``. The advertised shape is a pure
        function of the SQL plus the connection catalogue, so this runs whether
        or not the client actually sent a Describe — the two must agree for
        every client, not only the ones that asked first.

        Fails CLOSED on an arity mismatch: at that point the gateway has
        advertised a shape it cannot honour, and serving the rows anyway is the
        Bug-6776 corruption path. It reports the disagreement instead.

        Rows reaching the wire are already positional lists (``_normalize_jdbc_row``
        resolves dict rows against the EXECUTED names before this relabelling),
        so replacing the descriptor never moves a value between columns. A name
        difference at a position the gateway did NOT derive as computed means
        the executed column ORDER differs from the advertised order — that would
        move values, so it fails closed too.
        """
        derived = self._projected_result_shape(sql)
        if derived is None:
            return col_desc, None
        shape, computed = derived
        if not shape:
            return col_desc, None
        if len(shape) != len(col_desc):
            logger.error(
                "Bug-9433: result shape disagreement (pid=%d): described %d "
                "column(s), executed %d for %s",
                self._pid, len(shape), len(col_desc), _redact_sql_for_log(sql),
            )
            return None, (
                "The gateway described this statement as returning "
                f"{len(shape)} column(s) but the result carries "
                f"{len(col_desc)}. Re-prepare the statement; if it persists, "
                "alias each projected expression explicitly.",
                "42601",
            )
        # The executor gives duplicate output labels distinct dict keys. The
        # wire descriptor retains PostgreSQL's original, possibly repeated,
        # labels; accept only the executor's shared positional rename policy.
        from shared.result_column_names import disambiguate_column_names
        executor_names = disambiguate_column_names([name for name, _oid in shape])
        for idx, ((want_name, _want_oid), (got_name, _got_oid)) in enumerate(
            zip(shape, col_desc)
        ):
            if idx in computed:
                continue
            if (
                str(want_name).lower() != str(got_name).lower()
                and str(executor_names[idx]).lower() != str(got_name).lower()
            ):
                logger.error(
                    "Bug-9433: result column order disagreement (pid=%d) at "
                    "position %d: described %r, executed %r",
                    self._pid, idx, want_name, got_name,
                )
                return None, (
                    f"The gateway described column {idx + 1} of this statement "
                    f"as {want_name!r} but the result carries {got_name!r}. "
                    "Re-prepare the statement.",
                    "42601",
                )
        def served_oid(idx: int, described: int) -> int:
            executed = col_desc[idx][1]
            # The router reports a computed period only as the general family
            # "timestamp"; the described type also knows its time zone.
            if idx in computed and (described, executed) == (proto.OID_TIMESTAMPTZ, proto.OID_TIMESTAMP):
                return described
            return executed if idx in authoritative_oids else described

        return [(name, served_oid(idx, oid)) for idx, (name, oid) in enumerate(shape)], None

    @staticmethod
    def _table_reference_name(table: exp.Table) -> str:
        """Keep the Named Query sigil when SQLGlot parses it as a parameter."""
        node = table.this
        if isinstance(node, exp.Parameter):
            name = node.name
            return f"@{name}" if node.this.args.get("quoted") else f"@{name.lower()}"
        return table.name if node and node.args.get("quoted") else table.name.lower()

    @staticmethod
    def _extract_tables_via_sqlglot(sql: str) -> list[str]:
        """Extract table names using sqlglot AST.

        F-001-04: PostgreSQL folds *unquoted* identifiers to lowercase and
        treats *quoted* ones case-sensitively. Relation keys are lowercase
        slugs, so unquoted names are lowercased here (``FROM MODELX`` →
        ``modelx``) while quoted names keep their exact case. This mirrors the
        protocol catalogue lookup used by ``_client_kind_from_sql``.
        """
        try:
            parsed = sqlglot.parse(sql, read="postgres")
            if not parsed or parsed[0] is None:
                return []
            names: list[str] = []
            for scope in traverse_scope(parsed[0]):
                for _, source in scope.selected_sources.values():
                    if isinstance(source, exp.Table) and isinstance(source.this, (exp.Identifier, exp.Parameter)):
                        names.append(PGWireServer._table_reference_name(source))
            return names
        except sqlglot.errors.SqlglotError:
            logger.debug("[JDBC] could not resolve statement table references")
            return []

    @staticmethod
    def _extract_tables_via_regex(sql: str) -> list[str]:
        """Regex fallback for table extraction."""
        names = []
        for raw in _TABLE_NAME_REGEX.findall(sql):
            sigil = "@" if raw.startswith("@") else ""
            name = raw.removeprefix("@")
            if name.startswith('"'):
                names.append(sigil + name[1:-1].replace('""', '"'))
            else:
                names.append(raw.lower())
        return names



    async def _handle_user_query(self, sql: str, writer: asyncio.StreamWriter) -> None:
        # Bug-6592 F4: normalise a single trailing ``;`` so ``COMMIT;`` etc.
        # match the exact-string classifiers (otherwise LOCAL scope leaks).
        stripped = _strip_one_terminator(sql).upper()

        status_messages: list[bytes] = []
        if stripped.startswith("SET "):
            error = self._apply_set(sql, status_messages)
            if error:
                writer.write(proto.error_response(error[0], code=error[1]))
            else:
                for status in status_messages:
                    writer.write(status)
                writer.write(proto.command_complete("SET"))
            writer.write(self._ready_for_query())
            await writer.drain()
            return
        # SHOW — return a synthetic result row so pgJDBC/Looker Studio proceed.
        if stripped.startswith("SHOW "):
            col_desc, rows, show_error = self._handle_show_extended(stripped)
            if show_error is not None:
                writer.write(proto.error_response(show_error[0], code=show_error[1]))
                writer.write(self._ready_for_query())
                await writer.drain()
                return
            writer.write(proto.row_description(col_desc or []))
            for row in (rows or []):
                writer.write(proto.data_row(row, col_oids=[oid for _, oid in col_desc or []]))
            writer.write(proto.command_complete("SHOW"))
            writer.write(self._ready_for_query())
            await writer.drain()
            return
        transaction = _transaction_command(sql)
        if transaction is not None:
            error = self._apply_transaction_command(sql)
            if error is not None:
                writer.write(proto.error_response(error[0], code=error[1]))
            else:
                writer.write(proto.command_complete(transaction[0]))
            writer.write(self._ready_for_query())
            await writer.drain()
            return
        # DEALLOCATE — driver housekeeping on a reused pooled connection;
        # acknowledged as a no-op. SQL-level PREPARE / EXECUTE are not supported
        # and get no handling: they fail as invalid SQL (owner decision 2026-11-08).
        if stripped.startswith("DEALLOCATE"):
            writer.write(proto.command_complete("DEALLOCATE"))
            writer.write(self._ready_for_query())
            await writer.drain()
            return
        # DISCARD ALL — Npgsql session reset; acknowledge and clear session
        # state.  Bug-6929 / Bug-6792 / Bug-6592: without this, SET app.<name>
        # (SESSION or LOCAL scoped) permanently poisons $KPIs reads for the
        # rest of the connection.
        if stripped.startswith("DISCARD"):
            self._reset_session_settings("all", status_messages)
            self._in_explicit_txn = False
            for status in status_messages:
                writer.write(status)
            writer.write(proto.command_complete("DISCARD ALL"))
            writer.write(self._ready_for_query())
            await writer.drain()
            return

        if stripped.startswith("RESET ") or stripped == "RESET":
            target = stripped[6:].strip() if len(stripped) > 5 else "ALL"
            self._reset_session_settings(target, status_messages)
            for status in status_messages:
                writer.write(status)
            writer.write(proto.command_complete("RESET"))
            writer.write(self._ready_for_query())
            await writer.drain()
            return

        try:
            constant = self._try_constant_select(sql)
            is_scalar = constant is None and _is_constant_select_sqlglot(sql.strip().rstrip(";"))
            if is_scalar:
                constant = await self._eval_constant_select(sql)
        except CatalogueQueryError as exc:
            writer.write(proto.error_response(str(exc), code=exc.sqlstate))
            writer.write(self._ready_for_query())
            await writer.drain()
            return
        if is_scalar and constant is None:
            writer.write(proto.error_response(
                "Unsupported constant expression; the gateway can evaluate "
                "literal and simple scalar SELECTs only.",
                severity="ERROR",
                code="0A000",
            ))
            writer.write(self._ready_for_query())
            await writer.drain()
            return
        if constant is not None:
            col_desc, rows = constant
            writer.write(proto.row_description(col_desc))
            await self._write_rows(writer, rows, col_desc)
            writer.write(proto.command_complete(f"SELECT {len(rows)}"))
            writer.write(self._ready_for_query())
            await writer.drain()
            return

        notices: list[bytes] = []
        columns, rows, error = await self._execute_governed_jdbc(sql, notices=notices)
        if error is not None:
            writer.write(proto.error_response(error[0], code=error[1]))
        else:
            try:
                oids = [oid for _, oid in columns]
                for row in rows:
                    proto.data_row(row, col_oids=oids)
            except proto.BinaryEncodeError as exc:
                writer.write(proto.error_response(str(exc), code=exc.sqlstate))
            else:
                writer.write(proto.row_description(columns))
                await self._write_rows(writer, rows, columns)
                for notice in notices:
                    writer.write(notice)
                writer.write(proto.command_complete(f"SELECT {len(rows)}"))
        writer.write(self._ready_for_query())
        await writer.drain()


# ---------------------------------------------------------------------------
# Numeric value normalisation for JDBC wire
# ---------------------------------------------------------------------------

def _normalize_jdbc_value(
    v: object, is_numeric: bool = False, oid: int = proto.OID_TEXT,
) -> str:
    """Convert a JSON-deserialised value to a JDBC-wire text string.

    Bug-5383: asyncpg may return ``Decimal('1E+5')`` for aggregate results.
    Pydantic 2 serialises that as the JSON string ``"1.0E+5"`` (or the JSON
    number ``100000.0``).  The gateway receives the deserialised form — either
    a Python ``float`` (from a JSON number) or a ``str`` (from a JSON string
    that looks numeric).  A whole-number aggregate must render as a plain
    integer string (``"100000"``, not ``"1.0E+5"`` or ``"100000.0"``) so JDBC
    clients see the same integer the source returned.

    Bug-6054 (F-001-17): the previous implementation round-tripped EVERY value
    through ``float()`` with no type awareness. That silently corrupted data on
    two axes:
      * ``float`` has a 53-bit mantissa, so any integer above 2^53 (bigint
        surrogate keys, transaction ids) was rounded to the nearest double.
      * any TEXT value that happened to parse as a whole-number float (zip /
        product / account codes with leading zeros, ``"1e5"``-shaped strings)
        was rewritten into a different string.

    The corrected function is lossless and type-aware:
      * native ``int`` renders exactly at any magnitude (no float round-trip);
      * native ``float`` / ``Decimal`` whole numbers still normalise (Bug-5383);
      * a string value is reshaped ONLY when the result column's catalogue type
        is numeric (``is_numeric``) — a TEXT column value is returned verbatim;
      * even for a numeric column, an already-exact integer string is returned
        unchanged and scientific-notation shapes are normalised through
        ``Decimal`` (exact) rather than ``float`` (lossy above 2^53).

    Bug-10280 (owner decision 2026-10-01): the source's decimal scale is kept.
    A SUM over ``numeric(p,2)`` arrives as ``"782028.00"`` (or a ``Decimal``
    with exponent -2) and must reach the SQL client as ``782028.00``, exactly
    as the source returns it. Only scientific notation is rewritten, to plain
    positional text with the same digits; plain decimal text is never trimmed.
    A JSON ``float`` carries no scale, so its whole numbers still render as
    integers.
    """
    if isinstance(v, (list, tuple)) and (element_oid := array_element_oid(oid)):
        return catalogue_functions.format_array(
            _normalize_jdbc_array_items(v, element_oid), "JDBC result array",
        )
    if isinstance(v, (dict, list, tuple)) or (oid in _JSON_OIDS and isinstance(v, bool)):
        return json.dumps(v, ensure_ascii=False, allow_nan=False)
    # The wire encoder uses the column OID to recognise Boolean values.
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)  # exact at any magnitude — no precision loss
    if isinstance(v, Decimal):
        return _plain_decimal_text(v)
    if isinstance(v, float):
        if v == 0 and math.copysign(1, v) < 0:
            return "-0"
        if v.is_integer():
            return str(int(v))
        return str(v)

    s = str(v)
    # String values: only reshape numeric-typed columns (Bug-6054). A TEXT
    # column value (leading-zero codes, ``"1e5"``-shaped strings, oversized
    # numeric ids) must survive verbatim.
    if not is_numeric:
        return s
    # An exact integer string is already correct — never round-trip it (would
    # corrupt values above 2^53).
    if _INTEGER_STR_RE.match(s):
        return s
    # Plain decimal text already carries the source's scale (Bug-10280).
    if _PLAIN_DECIMAL_STR_RE.match(s):
        return s
    # Scientific notation: rewrite to plain positional text losslessly via
    # ``Decimal``.
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError):
        return s
    return _plain_decimal_text(d)


def _plain_decimal_text(d: Decimal) -> str:
    """Positional text for ``d`` with its own scale; no scientific notation.

    ``Decimal('782028.00')`` -> ``782028.00`` (scale kept, Bug-10280);
    ``Decimal('1E+5')`` / ``Decimal('1.0E+5')`` -> ``100000`` (Bug-5383).
    """
    if not d.is_finite():
        return str(d)
    return format(d, "f")


# A string that is already an exact integer literal (any magnitude).
_INTEGER_STR_RE = re.compile(r"^-?\d+$")
# Plain positional decimal text (no exponent), e.g. ``782028.00``.
_PLAIN_DECIMAL_STR_RE = re.compile(r"^-?\d+\.\d+$")


def _is_numeric_catalogue_type(type_str: str | None) -> bool:
    return _map_type_oid(type_str) in _PARAM_NUMERIC_OIDS


def _normalize_jdbc_array_items(items, element_oid: int):
    for item in items:
        if isinstance(item, (list, tuple)) and element_oid not in _JSON_OIDS:
            yield list(_normalize_jdbc_array_items(item, element_oid))
        elif isinstance(item, bool) and element_oid == proto.OID_BOOL:
            yield "t" if item else "f"
        elif item is None:
            yield None
        else:
            yield _normalize_jdbc_value(item, element_oid in _PARAM_NUMERIC_OIDS, element_oid)


_JSON_OIDS = frozenset(type_oid_by_name(sql_type) for sql_type in ("json", "jsonb"))


def _normalize_jdbc_row(
    row: object, col_names: list[str], numeric_cols: set[str], *,
    col_oids: list[int] | None = None, authoritative: set[int] | frozenset[int] = frozenset(),
) -> list:
    """Normalize values by position, using the router's type where supplied."""
    values = (row.get(name) for name in col_names) if isinstance(row, dict) else row
    out = []
    for idx, value in enumerate(values):
        oid = col_oids[idx] if col_oids and idx < len(col_oids) else proto.OID_TEXT
        name = col_names[idx] if idx < len(col_names) else ""
        numeric = oid in _PARAM_NUMERIC_OIDS if idx in authoritative else name.lower() in numeric_cols
        out.append(None if value is None else _normalize_jdbc_value(value, numeric, oid))
    return out


# ---------------------------------------------------------------------------
# Parameter substitution
# ---------------------------------------------------------------------------

# Bug-9235: the type a statement Describe reports for every parameter. A binary
# Bind value whose Parse OID was 0 is decoded with this same type.
_ADVERTISED_PARAM_OID = proto.OID_TEXT

# F-001-14: strip string and numeric literals so the INFO-level statement log
# never persists user data (e.g. WHERE-clause values that are PII under row
# security). Single-quoted strings collapse to '?', bare numbers to ?.
_STRING_LITERAL_RE = re.compile(r"'(?:[^']|'')*'")
_NUMERIC_LITERAL_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_LOG_SQL_MAX_LEN = 500


def _split_statements(sql: str) -> list[str]:
    """Split a simple-query message on top-level ``;`` (quotes and dollar
    quotes respected, via the sqlglot tokenizer); empty statements dropped."""
    from sqlglot.tokens import TokenType

    tokens = sqlglot.tokenize(sql, read="postgres")
    statements: list[str] = []
    start = 0
    for tok in tokens:
        if tok.token_type == TokenType.SEMICOLON:
            piece = sql[start:tok.start].strip()
            if piece:
                statements.append(piece)
            start = tok.end + 1
    tail = sql[start:].strip()
    if tail:
        statements.append(tail)
    return statements


def _native_reset_command(sql: str) -> str | None:
    """Recognize only the four local commands in asyncpg's native reset.

    Tokenization preserves statement/quoted-span boundaries. No general SQL
    batch or function execution is admitted by this finite correspondence.
    """
    from sqlglot.tokens import TokenType

    tokens = sqlglot.tokenize(sql, read="postgres")
    spelling = tuple(t.text.upper() for t in tokens)
    # PostgreSQL's tokenizer represents RESET's entire command tail as STRING,
    # not a quoted literal. Accept that exact ALL tail, never arbitrary text.
    if spelling == ("RESET", "ALL") and tokens[0].token_type == TokenType.COMMAND:
        return "RESET"
    if any(t.token_type in (TokenType.STRING, TokenType.IDENTIFIER) for t in tokens):
        return None
    return {
        ("SELECT", "PG_ADVISORY_UNLOCK_ALL", "(", ")"): "SELECT 1",
        ("CLOSE", "ALL"): "CLOSE CURSOR",
        ("UNLISTEN", "*"): "UNLISTEN",
    }.get(spelling)


def _redact_sql_for_log(sql: str) -> str:
    """Return a length-bounded, literal-stripped preview of *sql* for INFO logs."""
    redacted = _STRING_LITERAL_RE.sub("'?'", sql)
    redacted = _NUMERIC_LITERAL_RE.sub("?", redacted)
    redacted = " ".join(redacted.split())
    if len(redacted) > _LOG_SQL_MAX_LEN:
        redacted = redacted[:_LOG_SQL_MAX_LEN] + "…"
    return redacted


# F-001-06: a value may be inlined unquoted only when it is an
# unambiguous SQL numeric literal — strictly ``[-]digits[.digits]``. This
# rejects Python's looser forms (``0123`` leading zeros, ``1_000``
# underscores, ``+5``, surrounding whitespace, ``inf``/``nan``) that
# ``int()``/``float()`` accept but which either change the value or are a
# PostgreSQL syntax error.
_STRICT_NUMERIC_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$")
_TYPED_DECIMAL_OIDS = frozenset({proto.OID_NUMERIC, proto.OID_FLOAT4, proto.OID_FLOAT8})


def _substitute_params(
    sql: str,
    params: list[str | bytes | None],
    param_oids: list[int] | None = None,
    *,
    null_type_oids: list[int] | None = None,
    max_chars: int | None = None,
) -> str:
    """Replace $1, $2, ... placeholders with typed, safe SQL literals.

    Wave C #6: the gateway TERMINATES each bound parameter into a safe SQL literal
    at the gateway (there is no downstream connector-native bind API), and never
    guesses. A client-declared typed NULL keeps its SQL type; an inferred type
    only controls Describe and Bind decoding, so an untyped NULL remains NULL.
    A value with a numeric OID is
    inlined raw ONLY after a strict numeric-literal check (else quoted as text so
    a malformed numeric never reaches the source as raw SQL). Bytea stays
    binary through the canonical hex decoder and the router's dialect renderers.
    Each other supported type — text, bool, date/time/timestamp, uuid — is quoted as a
    string literal with internal quotes doubled, so an embedded quote or semicolon
    can never break out of the literal (injection-safe). A non-NULL parameter
    whose resolved type OID is outside the supported set raises
    :class:`proto.ParamDecodeError` (a stable protocol error), rather than being
    mis-typed. OID 0 (unspecified) stays quoted — PostgreSQL infers the type
    in context, without guessing from the value's shape.

    Type fidelity (F-001-06): numeric-looking text such as a zip code declared
    VARCHAR stays quoted so PostgreSQL preserves its type.
    """
    oids = param_oids or []

    # The connection charges text by character. Reserve before slicing,
    # escaping or hex encoding, including repeated uses of the same value.
    out: list[str] = []

    def reserve(size: int) -> None:
        nonlocal max_chars
        if max_chars is not None:
            if size > max_chars:
                raise proto.ParamDecodeError(
                    "Bound SQL exceeds this connection's session state allowance. "
                    "Close prepared statements or cursors, or reset session settings, then retry.",
                    sqlstate="54000",
                )
            max_chars -= size

    def append_span(start: int, end: int) -> None:
        reserve(end - start)
        out.append(sql[start:end])

    def append_literal(number: int, start: int, end: int) -> None:
        idx = number - 1
        if idx < 0 or idx >= len(params):
            append_span(start, end)
            return
        val = params[idx]
        declared_oid = oids[idx] if idx < len(oids) else 0
        if val is None:
            null_oids = oids if null_type_oids is None else null_type_oids
            null_oid = null_oids[idx] if idx < len(null_oids) else 0
            type_name = _TYPE_OID_TO_NAME.get(null_oid)
            literal = f"CAST(NULL AS {type_name})" if type_name else "NULL"
            reserve(len(literal))
            out.append(literal)
            return
        if declared_oid != 0 and declared_oid not in proto.SUPPORTED_PARAM_OIDS:
            # Unsupported parameter type: refuse rather than mis-type it. The Bind
            # handler turns this into a stable protocol ErrorResponse (#6).
            raise proto.ParamDecodeError(
                f"parameter ${idx + 1} has unsupported type OID {declared_oid}; "
                "the gateway cannot terminate it into a safe SQL literal."
            )
        if isinstance(val, bytes):
            if max_chars is not None:
                wrapper = render_node(postgres_binary_literal(b""), "postgresql")
                reserve(len(wrapper) + 2 * len(val))
            out.append(render_node(postgres_binary_literal(val), "postgresql"))
            return
        cast = declared_oid in _TYPED_DECIMAL_OIDS
        if cast:
            suffix = f" AS {_TYPE_OID_TO_NAME[declared_oid]})"
            reserve(len("CAST(") + len(suffix))
            out.append("CAST(")
        reserve(len(val))
        if declared_oid in proto.NUMERIC_PARAM_OIDS and _STRICT_NUMERIC_RE.match(val):
            out.append(val)
        else:
            reserve(2 + val.count("'"))
            out.append("'" + val.replace("'", "''") + "'")
        if cast:
            out.append(suffix)

    pos = 0
    for start, end, number in _param_placeholders(sql):
        append_span(pos, start)
        append_literal(number, start, end)
        pos = end
    append_span(pos, len(sql))
    return "".join(out)


# ---------------------------------------------------------------------------
# Column parsing — handles both list-of-dicts and list-of-strings
# ---------------------------------------------------------------------------

def _parse_columns(columns_meta: list) -> list[tuple[str, int]]:
    """
    Parse column metadata from query-router response.
    Handles both formats:
      - list of dicts: [{"name": "col", "type": "text"}, ...]
      - list of strings: ["col1", "col2", ...]
    """
    result = []
    for i, col in enumerate(columns_meta):
        if isinstance(col, dict):
            result.append((col.get("name", f"col{i}"), _map_type_oid(col.get("type", "text"))))
        else:
            result.append((str(col), proto.OID_TEXT))
    return result


# ---------------------------------------------------------------------------
# Type OID mapping
# ---------------------------------------------------------------------------

def _map_type_oid(type_str: str | None) -> int:
    oid = _type_oid(type_str)
    # Query results expose text for character data, including catalogue VARCHAR.
    return proto.OID_TEXT if oid == _OID_VARCHAR else oid


# ---------------------------------------------------------------------------
# Server factory
# ---------------------------------------------------------------------------

class TransportSecurityError(BaseException):
    """Startup refused because the JDBC transport posture is insecure (Wave C #2).

    Deliberately a ``BaseException`` (not ``Exception``): a refuse-to-start is a
    fatal configuration error like ``SystemExit``, and MUST NOT be swallowed by the
    broad ``except Exception`` around ``start_jdbc_server`` in the lifespan (which
    would otherwise let the gateway come up degraded — XMLA serving, no JDBC —
    instead of refusing). Propagating past that handler aborts startup, so a
    production gateway with password auth + TLS disabled never serves.
    """


def validate_transport_security(cfg) -> None:
    """Wave C #2: the JDBC listener must not START with password/JWT auth + TLS
    disabled unless local dev has EXPLICITLY opted out.

    TLS-required password/JWT auth is the complete JDBC auth contract, and TLS is
    required BY DEFAULT. ``start_jdbc_server`` calls this before binding the
    listener, so a misconfigured production gateway never opens a plaintext port.
    It raises :class:`TransportSecurityError` unless EITHER:

      * TLS is properly enabled AND required — ``GATEWAY_SSL_ENABLED`` with a
        cert+key AND ``GATEWAY_SSL_REQUIRED`` (plaintext startups refused per
        connection); OR
      * the EXPLICIT local-dev opt-out ``GATEWAY_ALLOW_INSECURE_TRANSPORT`` is set.
    """
    allow_insecure = getattr(cfg, "GATEWAY_ALLOW_INSECURE_TRANSPORT", False)
    ssl_required = getattr(cfg, "GATEWAY_SSL_REQUIRED", False)
    ssl_enabled = getattr(cfg, "GATEWAY_SSL_ENABLED", False)
    # Enforce only on a concrete, fully-resolved boolean configuration (a real
    # pydantic Settings). A config whose transport flags are not concrete booleans
    # is not a real deployment configuration and is not validated here.
    if not all(isinstance(v, bool) for v in (allow_insecure, ssl_required, ssl_enabled)):
        return
    if allow_insecure:
        logger.warning(
            "GATEWAY_ALLOW_INSECURE_TRANSPORT=true overrides GATEWAY_SSL_REQUIRED. "
            "The JDBC listener can accept plaintext connections and transmit "
            "credentials in the clear. Use this only for local development."
        )
        return

    problems: list[str] = []
    if not ssl_required:
        problems.append("GATEWAY_SSL_REQUIRED is False (plaintext startups accepted)")
    if not ssl_enabled:
        problems.append("GATEWAY_SSL_ENABLED is False (no TLS listener)")
    elif not (getattr(cfg, "GATEWAY_SSL_CERT_FILE", "")
              and getattr(cfg, "GATEWAY_SSL_KEY_FILE", "")):
        problems.append("GATEWAY_SSL_CERT_FILE / GATEWAY_SSL_KEY_FILE are not set")
    if problems:
        raise TransportSecurityError(
            "Gateway refuses to start: TLS is required by default but the JDBC "
            "transport is not secured (" + "; ".join(problems) + "). Provision TLS "
            "for production (GATEWAY_SSL_ENABLED=true with cert/key + "
            "GATEWAY_SSL_REQUIRED=true), or set "
            "GATEWAY_ALLOW_INSECURE_TRANSPORT=true for local development."
        )


def _build_ssl_context() -> ssl.SSLContext | None:
    """Build an SSLContext from gateway settings; return None when SSL is disabled."""
    if not settings.GATEWAY_SSL_ENABLED:
        return None
    cert = settings.GATEWAY_SSL_CERT_FILE
    key = settings.GATEWAY_SSL_KEY_FILE
    if not cert or not key:
        raise RuntimeError(
            "GATEWAY_SSL_ENABLED=True but GATEWAY_SSL_CERT_FILE / "
            "GATEWAY_SSL_KEY_FILE are not set"
        )
    for path, label in [(cert, "cert"), (key, "key")]:
        if not os.path.isfile(path):
            raise RuntimeError(f"SSL {label} file not found: {path}")

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=cert, keyfile=key)
    if settings.GATEWAY_SSL_CA_FILE:
        if not os.path.isfile(settings.GATEWAY_SSL_CA_FILE):
            raise RuntimeError(
                f"SSL CA file not found: {settings.GATEWAY_SSL_CA_FILE}"
            )
        ctx.load_verify_locations(cafile=settings.GATEWAY_SSL_CA_FILE)
        ctx.verify_mode = ssl.CERT_OPTIONAL
    return ctx


# The task of every JDBC client handler still running. The shutdown waits on
# these, not on ``Server.wait_closed()``: under uvloop, the gateway's production
# loop, ``wait_closed()`` returns once the listener closes, whatever sessions are
# still open (Bug-18670).
_session_tasks: set[asyncio.Task] = set()


async def _serve_session(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    task = asyncio.current_task()
    _session_tasks.add(task)
    try:
        await PGWireServer().handle_client(reader, writer)
    finally:
        _session_tasks.discard(task)


async def wait_for_jdbc_sessions(timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for every open JDBC session to end.

    Never cancels a session. Returns False when sessions are still open at the
    deadline.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    # A connection accepted just before the listener closed registers late.
    while pending := {task for task in _session_tasks if not task.done()}:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.wait(pending, timeout=remaining)
    return True


async def start_jdbc_server() -> asyncio.Server:
    """
    Start the asyncio TCP server on JDBC_PORT.
    Returns the asyncio.Server object, already accepting connections; the
    caller owns closing it (``main._jdbc_serve`` explains why it does not call
    ``serve_forever``) and waits for its sessions with ``wait_for_jdbc_sessions``.
    """
    global _ssl_context
    # Wave C #2: refuse to bind the JDBC listener when the transport posture is
    # insecure (password/JWT auth + TLS disabled) unless local dev opted out.
    validate_transport_security(settings)
    reported_server_version()
    port = settings.JDBC_PORT

    _ssl_context = _build_ssl_context()
    if _ssl_context:
        logger.info("JDBC SSL/TLS enabled (cert=%s)", settings.GATEWAY_SSL_CERT_FILE)

    server = await asyncio.start_server(
        _serve_session,
        host="0.0.0.0",
        port=port,
    )
    logger.info("JDBC wire protocol server listening on port %d", port)
    return server
