"""
In-memory SQLite catalogue emulating PostgreSQL pg_catalog and
information_schema for the JDBC gateway.

Replaces pattern-matched metadata handlers with a real SQL engine.
Any client SQL that references system catalogues is executed against
SQLite; user queries fall through to the query-router.

OID layout:
  Public schema  : 2200
  Info schema    : 2201
  Tables         : 16384 + index
  Index objects  : table_oid + 100000
  PK constraints : table_oid + 200000
  FK constraints : table_oid + 300000 + ordinal
"""
from __future__ import annotations

import logging
import operator
import re
import sqlite3
import threading
import time

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import InvalidOperation
from functools import lru_cache

import sqlglot
from sqlglot import exp

from src.jdbc import catalogue_functions as _fns
from src.jdbc import catalogue_sql as _catalogue_sql
from src.jdbc import constant_numeric as _constant_numeric
from src.jdbc import pg_catalogue_layout as _layout
from src.trust_metadata import build_trust_footer
from shared.semantic.pg_numeric import (
    NumericError, numeric_error_sqlstate, numeric_nonzero_divisor,
)
from shared.type_family import parse_scalar_type

logger = logging.getLogger(__name__)


# Catalogue failures log the statement up to this length (orchestrator
# request 2026-09-30: the 300-character preview cut off the failing construct).
_LOG_SQL_LIMIT = 4000
# SQLite virtual-machine steps between two checks of a statement's deadline.
_PROGRESS_INTERVAL = 1000
_STATEMENT_TIMEOUT = "canceling statement due to statement timeout"
_STATEMENT_CANCELLED = "canceling statement due to user request"


# A DataRow's framing (type byte, length word, field count) and the length
# word each field carries, NULL included.
_ROW_FRAME_BYTES = 7
_FIELD_FRAME_BYTES = 4


def result_field_bytes(value: object) -> int:
    """Text-format DataRow size of a field, including its length word."""
    if value is None:
        return _FIELD_FRAME_BYTES
    if isinstance(value, (bytes, bytearray)):
        return _FIELD_FRAME_BYTES + len(value)
    return _FIELD_FRAME_BYTES + len(str(value).encode("utf-8", "surrogatepass"))


def result_row_bytes(row) -> int:
    """Bytes one result row takes as a text-format DataRow."""
    return _ROW_FRAME_BYTES + sum(result_field_bytes(value) for value in row)


def _sqlite_error(exc: sqlite3.Error) -> tuple[str, str]:
    """Translate SQLite failures to their PostgreSQL meaning."""
    sqlite_code = getattr(exc, "sqlite_errorcode", None)
    if sqlite_code == sqlite3.SQLITE_TOOBIG:
        return f"catalogue value exceeds the limit of {_fns.MAX_VALUE_BYTES:,} bytes", "54000"
    message = str(exc)
    if sqlite_code in (sqlite3.SQLITE_AUTH, sqlite3.SQLITE_READONLY) or message.startswith("not authorized"):
        return "Permission denied by the read-only Tessallite catalogue", "42501"
    if message.startswith("no such function: "):
        function = message.removeprefix("no such function: ")
        return f"function {function.lower()} is not supported by the Tessallite catalogue", "42883"
    if message.startswith("no such table: "):
        relation = message.removeprefix("no such table: ")
        return f"relation {relation} does not exist in the Tessallite catalogue", "42P01"
    if message.startswith("no such column: "):
        return message, "42703"
    return message, "42601"


class CatalogueQueryError(Exception):
    """Raised when a genuinely catalogue-shaped query fails in the SQLite engine.

    F-001-03: lets the gateway emit an honest ErrorResponse instead of a
    fabricated empty success result.
    """

    def __init__(self, message: str, sqlstate: str = "42601") -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def _utc_now_iso() -> str:
    """ISO-8601 UTC timestamp for the SQLite-registered now()/current_timestamp()."""
    return datetime.now(timezone.utc).isoformat(sep=" ", timespec="seconds")


def _utc_current_time_iso() -> str:
    """PostgreSQL CURRENT_TIME value for the tableless scalar evaluator."""
    return datetime.now(timezone.utc).timetz().isoformat(timespec="microseconds")

PUBLIC_SCHEMA_OID = 2200
_INFO_SCHEMA_OID = 2201
_TABLE_OID_BASE = 16384
# PostgreSQL's fixed OIDs of the catalogue tables named by classoid columns.
_PG_CLASS_CLASS_OID = 1259
_INFO_VIEW_OID_BASE = 16384 + 90000
# Each listed relation's row type and its array type (as PostgreSQL creates
# them): relation OID + these offsets.
_ROW_TYPE_OFFSET = 400000
_ROW_ARRAY_TYPE_OFFSET = 500000
_PG_NAMESPACE_CLASS_OID = 2615
_INFORMATION_SCHEMA_OID = _layout.load_layout().namespaces["information_schema"]
_BTREE_AM_OID = 403
_HEAP_AM_OID = 2

# -----------------------------------------------------------------------
# SQLite authorizer — strict read-only allowlist for the query connection
# -----------------------------------------------------------------------
# sqlite3 action codes used by the authorizer callback:
_SQLITE_SELECT = 21
_SQLITE_READ = 20
_SQLITE_FUNCTION = 31
_SQLITE_PRAGMA = 19

_SQLITE_OK = 0
_SQLITE_DENY = 1

# Actions we explicitly permit on the catalogue query connection.
_ALLOWED_ACTIONS: frozenset[int] = frozenset({
    _SQLITE_SELECT,
    _SQLITE_READ,
    _SQLITE_FUNCTION,
})


def _catalogue_authorizer(action: int, arg1, arg2, db_name, trigger) -> int:
    """Authorizer callback for the read-only catalogue connection.

    Permits only SELECT, READ, FUNCTION, and read-only PRAGMA operations.
    Everything else (ATTACH, DETACH, INSERT, UPDATE, DELETE, CREATE, DROP,
    ALTER, REINDEX, etc.) is denied.
    """
    if action in _ALLOWED_ACTIONS:
        return _SQLITE_OK
    # Allow read-only PRAGMAs (queries with no value argument).
    # arg1 is the pragma name, arg2 is the value (None for reads).
    if action == _SQLITE_PRAGMA and arg2 is None:
        return _SQLITE_OK
    return _SQLITE_DENY

# -----------------------------------------------------------------------
# Type OID constants and mappings
# -----------------------------------------------------------------------
_OID_BOOL = 16
_OID_BYTEA = 17
_OID_INT2 = 21
_OID_INT4 = 23
_OID_INT8 = 20
_OID_OID = 26
_OID_TEXT = 25
_OID_VARCHAR = 1043
_OID_FLOAT4 = 700
_OID_FLOAT8 = 701
_OID_NUMERIC = 1700
_OID_DATE = 1082
_OID_TIME = 1083
_OID_TIMESTAMP = 1114
_OID_TIMESTAMPTZ = 1184
_OID_TIMETZ = 1266

_TYPE_OIDS = {
    exp.DType.BOOLEAN: _OID_BOOL,
    exp.DType.BINARY: _OID_BYTEA,
    exp.DType.VARBINARY: _OID_BYTEA,
    exp.DType.BIT: _OID_BOOL,  # Bare SQL Server BIT; sized bit strings parse as text.
    exp.DType.TINYINT: _OID_INT2,
    exp.DType.SMALLINT: _OID_INT2,
    exp.DType.USMALLINT: _OID_INT4,
    exp.DType.INT: _OID_INT4,
    exp.DType.UINT: _OID_INT8,
    exp.DType.BIGINT: _OID_INT8,
    exp.DType.FLOAT: _OID_FLOAT4,
    exp.DType.DOUBLE: _OID_FLOAT8,
    exp.DType.DATE: _OID_DATE,
    exp.DType.TIME: _OID_TIME,
    exp.DType.TIMETZ: _OID_TIMETZ,
    exp.DType.DATETIME: _OID_TIMESTAMP,
    exp.DType.DATETIME64: _OID_TIMESTAMP,
    exp.DType.TIMESTAMP: _OID_TIMESTAMP,
    exp.DType.TIMESTAMPNTZ: _OID_TIMESTAMP,
    exp.DType.TIMESTAMPTZ: _OID_TIMESTAMPTZ,
    exp.DType.TIMESTAMPLTZ: _OID_TIMESTAMPTZ,
}

_NUMERIC_METADATA = {
    _OID_INT2: ("16", "0"),
    _OID_INT4: ("32", "0"),
    _OID_INT8: ("64", "0"),
    _OID_FLOAT4: ("24", None),
    _OID_FLOAT8: ("53", None),
}

# Built-in type names by OID, from the generated PostgreSQL layout.
_TYPE_OID_TO_NAME: dict[int, str] = {
    int(row[0]): row[1] for row in _layout.load_layout().type_rows
}

# Bug-10309: information_schema.columns.data_type carries the SQL-standard type
# name in PostgreSQL ("double precision", "integer"); only udt_name carries the
# internal name ("float8", "int4"). Power BI's PostgreSQL connector types a
# column from data_type, so an internal name made it an unknown type and the
# connector refused to fold any visual over that column.
_SQL_STANDARD_TYPE_NAME: dict[str, str] = {
    "bool": "boolean",
    "int8": "bigint",
    "int2": "smallint",
    "int4": "integer",
    "float4": "real",
    "float8": "double precision",
    "varchar": "character varying",
    "time": "time without time zone",
    "timetz": "time with time zone",
    "timestamp": "timestamp without time zone",
    "timestamptz": "timestamp with time zone",
}


def _information_schema_data_type(udt_name: str, oid: int | None = None) -> str:
    if oid is not None and _catalogue_sql.array_element_oid(oid) is not None:
        return "ARRAY"
    return _SQL_STANDARD_TYPE_NAME.get(udt_name, udt_name)


@lru_cache(maxsize=512)
def _type_oid(data_type: str | None) -> int:
    """PostgreSQL wire type for a declared model column."""
    parsed = parse_scalar_type(data_type)
    if parsed is None:
        return _OID_TEXT
    kind = parsed.this
    if kind in (exp.DType.JSON, exp.DType.JSONB):
        return _catalogue_sql.type_oid_by_name(parsed.sql(dialect="postgres")) or _OID_TEXT
    if kind == exp.DType.ARRAY and parsed.expressions:
        element = parsed.expressions[0]
        while isinstance(element, exp.DataType) and element.this == exp.DType.ARRAY and element.expressions:
            element = element.expressions[0]
        element_oid = _type_oid(element.sql(dialect="postgres"))
        return _catalogue_sql.array_oid(element_oid)
    spelling = (data_type or "").partition("(")[0].strip().casefold()
    # Keep the catalogue's VARCHAR spelling and PostgreSQL's bare FLOAT default.
    if kind == exp.DType.VARCHAR and spelling == "varchar":
        return _OID_VARCHAR
    if kind == exp.DType.FLOAT and spelling == "float":
        precision = parsed.expressions[0].this.name if parsed.expressions else ""
        if precision.isdecimal() and int(precision) <= 24:
            return _OID_FLOAT4
        return _OID_FLOAT8
    if kind in _TYPE_OIDS:
        return _TYPE_OIDS[kind]
    if kind in exp.DataType.REAL_TYPES or kind in exp.DataType.INTEGER_TYPES:
        return _OID_NUMERIC
    return _OID_TEXT


def _numeric_metadata(data_type: str, oid: int) -> tuple[str | None, str | None]:
    if oid != _OID_NUMERIC:
        return _NUMERIC_METADATA.get(oid, (None, None))
    parsed = parse_scalar_type(data_type)
    if parsed is not None and parsed.expressions:
        precision, *scales = [param.this for param in parsed.expressions]
        if precision.is_int and all(scale.is_int for scale in scales):
            return str(precision.to_py()), str(scales[0].to_py()) if scales else "0"
    return None, None


def _numeric_typmod(data_type: str, oid: int) -> int:
    if oid == _OID_NUMERIC:
        precision, scale = _numeric_metadata(data_type, oid)
        if precision is not None and scale is not None:
            return ((int(precision) << 16) | (int(scale) & _fns.NUMERIC_TYPMOD_SCALE_MASK)) + 4
    return -1


# -----------------------------------------------------------------------
# Detect whether SQL references catalogue objects
# -----------------------------------------------------------------------
_CATALOGUE_RE = re.compile(
    r"""
    \bpg_[a-z0-9_]+\b
    | \binformation_schema\b
    | "?info"?\s*\.\s*"?model_freshness"?
    | "?info"?\s*\.\s*"?model_lineage"?
    | "?info"?\s*\.\s*"?model_owners"?
    | \bversion\s*\(\s*\)
    | \bcurrent_schemas?\s*\(
    | \bsession_user\b
    | \bcurrent_user\b
    | \bcurrent_catalog\b
    | \bcurrent_setting\s*\(
    """,
    re.IGNORECASE | re.VERBOSE,
)

# F-001-03: catalogue object / function names used by the AST router to
# confirm a query genuinely references the catalogue (not a model relation
# whose literal merely mentions a token). Schemas: pg_catalog / information_schema / info.
_CATALOGUE_SCHEMAS: frozenset[str] = frozenset({
    "pg_catalog", "information_schema", "info",
})
_CATALOGUE_TABLE_PREFIXES: tuple[str, ...] = ("pg_",)
_CATALOGUE_TABLE_NAMES: frozenset[str] = frozenset({
    "model_freshness", "model_lineage", "model_owners",
})

# -----------------------------------------------------------------------
# SQL translation: PostgreSQL -> SQLite through sqlglot (Bug-10539,
# ``catalogue_sql`` and ``shared.sqlglot_pg_catalogue``). No regex rewrites.
# -----------------------------------------------------------------------

def _transform_sql(sql: str) -> str:
    """The SQLite text a PostgreSQL catalogue statement runs as."""
    return _catalogue_sql.translate(sql).sql


_STATIC_NAMESPACE_DESCRIPTIONS = (
    (11, "system catalog schema"),
    (PUBLIC_SCHEMA_OID, "standard public schema (empty)"),
    (_INFO_SCHEMA_OID, "Tessallite trust signals (freshness, lineage, owners)"),
)

_REG_TYPE_NAMES = ("regclass", "regtype", "regproc", "regprocedure", "regnamespace", "regrole")
_REG_TYPE_BY_OID = {
    2205: "regclass", 2206: "regtype", 24: "regproc", 2202: "regprocedure",
    4089: "regnamespace", 4096: "regrole",
}


@lru_cache(maxsize=1)
def _type_rows_by_oid() -> dict[int, dict]:
    """Built-in pg_type rows by OID, with the namespace name (format_type)."""
    layout = _layout.load_layout()
    namespace_by_oid = {oid: name for name, oid in layout.namespaces.items()}
    rows = {}
    for values in layout.type_rows:
        row = dict(zip(layout.type_columns, values))
        row["nspname"] = namespace_by_oid.get(int(row["typnamespace"]))
        rows[int(row["oid"])] = row
    return rows


def _format_type_name(oid, typmod):
    return _fns.format_type(oid, typmod, _type_rows_by_oid())


def _pg_get_userbyid(oid, role_name: str = "tessallite"):
    if oid is None:
        return None
    return role_name if int(oid) == 10 else f"unknown (OID={int(oid)})"


def _current_schemas(include_implicit):
    return _fns.current_schemas(include_implicit)


class _GuardedFunctions:
    """Registers functions so a PostgreSQL-style failure keeps its message.

    SQLite reports any exception from a Python function as "user-defined
    function raised exception"; the message of a ``CatalogueFunctionError`` is
    kept on the catalogue and reported instead.
    """

    def __init__(self, conn: sqlite3.Connection, owner: "CatalogueDB") -> None:
        self._conn = conn
        self._owner = owner

    def _guard(self, name: str, fn):
        owner = self._owner

        def guarded(*args):
            try:
                return fn(*args)
            except _fns.CatalogueFunctionError as exc:
                owner._function_error = f"{name}: {exc}"
                owner._function_sqlstate = exc.sqlstate
                raise
            except NumericError as exc:
                owner._function_error = str(exc)
                owner._function_sqlstate = numeric_error_sqlstate(str(exc))
                raise

        return guarded

    def create_function(self, name: str, nargs: int, fn) -> None:
        self._conn.create_function(name, nargs, self._guard(name, fn), deterministic=False)

    def create_aggregate(self, name: str, nargs: int, cls) -> None:
        guard = self._guard

        class Guarded(cls):
            def step(self, *args):
                return guard(name, super().step)(*args)

            def finalize(self):
                return guard(name, super().finalize)()

        self._conn.create_aggregate(name, nargs, Guarded)


# PostgreSQL 15 system columns (name, type): every table has them.
_SYSTEM_COLUMNS = (
    (-1, "ctid", 27), (-2, "xmin", 28), (-3, "cmin", 29),
    (-4, "xmax", 28), (-5, "cmax", 29), (-6, "tableoid", 26),
)


def _attribute_row(relid: int, attnum: int, name: str, type_oid: int, typmod: int = -1) -> dict:
    return {
        "attrelid": relid, "attname": name, "atttypid": type_oid,
        "attstattarget": -1, "attlen": -1, "attnum": attnum, "attndims": 0,
        "attcacheoff": -1, "atttypmod": typmod, "attbyval": "f", "attalign": "i",
        "attstorage": "x", "attcompression": "", "attnotnull": "f",
        "atthasdef": "f", "atthasmissing": "f", "attidentity": "",
        "attgenerated": "", "attisdropped": "f", "attislocal": "t",
        "attinhcount": 0, "attcollation": 0,
    }


def _pg_int_array(values: list[int]) -> str:
    """PostgreSQL text form of an int2[] (``{1,2}``)."""
    return "{" + ",".join(str(v) for v in values) + "}"


def _constraint_row(
    *, oid: int, conname: str, contype: str, connamespace: int, conrelid: int,
    conindid: int, conkey: list[int], confrelid: int = 0,
    confkey: list[int] | None = None,
) -> dict:
    foreign = contype == "f"
    return {
        "oid": oid, "conname": conname, "connamespace": connamespace,
        "contype": contype, "condeferrable": "f", "condeferred": "f",
        "convalidated": "t", "conrelid": conrelid, "contypid": 0,
        "conindid": conindid, "conparentid": 0, "confrelid": confrelid,
        "confupdtype": "a" if foreign else " ",
        "confdeltype": "a" if foreign else " ",
        "confmatchtype": "s" if foreign else " ",
        "conislocal": "t", "coninhcount": 0, "connoinherit": "t",
        "conkey": _pg_int_array(conkey),
        "confkey": _pg_int_array(confkey) if confkey else None,
    }


class CatalogueDB:
    """In-memory SQLite database holding PG system catalogue tables."""

    def __init__(
        self,
        model_names: list[str],
        table_columns: dict[str, list[dict]],
        table_descriptions: dict[str, str] | None = None,
        table_trust_meta: dict[str, dict] | None = None,
        table_model_id: dict[str, str] | None = None,
        table_foreign_keys: dict[str, list[dict[str, str]]] | None = None,
        table_row_estimates: dict[str, int | float | None] | None = None,
        looker_enabled: bool = True,
        looker_relations: set[str] | None = None,
        tenant_slug: str = "tessallite",
        table_project_slug: dict[str, str] | None = None,
        session_user: str | None = None,
        session_settings: dict[str, str] | None = None,
    ) -> None:
        # Filter out Looker relations when disabled
        if not looker_enabled and looker_relations:
            model_names = [n for n in model_names if n not in looker_relations]
            table_columns = {
                k: v for k, v in table_columns.items() if k not in looker_relations
            }
            table_descriptions = {
                k: v for k, v in (table_descriptions or {}).items()
                if k not in looker_relations
            }
            table_trust_meta = {
                k: v for k, v in (table_trust_meta or {}).items()
                if k not in looker_relations
            }
            table_model_id = {
                k: v for k, v in (table_model_id or {}).items()
                if k not in looker_relations
            }
            table_foreign_keys = {
                k: v for k, v in (table_foreign_keys or {}).items()
                if k not in looker_relations
            }
            table_row_estimates = {
                k: v for k, v in (table_row_estimates or {}).items()
                if k not in looker_relations
            }

        self._model_names = model_names
        self._table_columns = table_columns
        self._table_descriptions = table_descriptions or {}
        self._table_trust_meta = table_trust_meta or {}
        self._table_model_id = table_model_id or {}
        self._table_foreign_keys = table_foreign_keys or {}
        self._table_row_estimates = table_row_estimates or {}
        self._tenant_slug = tenant_slug or "tessallite"
        self._table_project_slug = table_project_slug or {}
        # Bug-10586: the connection's authenticated login name. It is the one
        # imitated role (OID 10): current_user, session_user, pg_roles,
        # pg_user, pg_get_userbyid and relation owners all report it.
        self._session_user = session_user or "tessallite"
        self._session_settings = dict(session_settings or {})
        # Clients such as pgJDBC derive their limit from the `name` type, so
        # pg_settings and the type reported below carry one bound. A relation's
        # columns may load after the limit was read, so the bound is fixed by
        # what is known before they load: the reported default covers every
        # field name the model allows, and each listed relation adds the names
        # derived from it (its row array type, primary-key index and declared
        # foreign keys), whether or not its columns have loaded.
        names = [slug for slug in self._table_project_slug.values() if slug]
        names.append(self._tenant_slug)
        for name in model_names:
            names += [name, f"_{name}", f"{name}_pkey"]
            if self._table_foreign_keys.get(name):
                names.append(f"{name}_fkey_{len(self._table_foreign_keys[name])}")
        names += [col["name"] for cols in table_columns.values() for col in cols if col.get("name")]
        limit = max(int(_layout.setting_value("max_identifier_length")),
                    max(len(name.encode("utf-8")) for name in names))
        self._session_settings["max_identifier_length"] = str(limit)

        # Build project-slug → namespace OID mapping. Each unique project
        # slug gets its own pg_namespace entry (OIDs starting at 2202).
        # Tables without a project slug fall back to "public" (OID 2200).
        unique_slugs = sorted(set(self._table_project_slug.values()))
        self._project_schema_oid: dict[str, int] = {}
        for i, slug in enumerate(unique_slugs):
            self._project_schema_oid[slug] = 2202 + i

        self._lookup_cache: dict[str, dict[int, str]] = {}
        self._function_error: str | None = None
        self._function_sqlstate: str | None = None
        # The running statement's deadline (time.monotonic) and cancel event.
        self._deadline: float | None = None
        self._cancel: threading.Event | None = None

        # Build the catalogue in a named in-memory database so we can
        # re-open it read-only for query execution (H-001 hardening).
        self._db_uri = "file:catalogue_{:x}?mode=memory&cache=shared".format(
            id(self),
        )
        self._conn_rw = sqlite3.connect(
            self._db_uri, uri=True, check_same_thread=False,
        )
        self._conn_rw.execute("PRAGMA journal_mode = OFF")
        self._conn_rw.execute("PRAGMA synchronous = OFF")
        self._register_functions(self._conn_rw)
        self._create_tables(self._conn_rw)
        self._populate(self._conn_rw)

        # Open a second handle for query execution, set to query_only
        # plus a strict authorizer that rejects anything beyond SELECT.
        self._conn = sqlite3.connect(
            self._db_uri,
            uri=True,
            check_same_thread=False,
        )
        self._conn.execute("PRAGMA query_only = ON")
        # PostgreSQL's LIKE is case-sensitive (ILIKE is translated to LOWER()).
        self._conn.execute("PRAGMA case_sensitive_like = ON")
        self._conn.set_authorizer(_catalogue_authorizer)
        self._conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _fns.MAX_VALUE_BYTES)
        self._conn.set_progress_handler(self._progress, _PROGRESS_INTERVAL)
        self._register_functions(self._conn)

    # -------------------------------------------------------------------
    # Statement budget: a deadline and a cancel, checked by SQLite's
    # progress handler and by the functions that loop in Python.
    # -------------------------------------------------------------------
    def _stop_reason(self) -> str | None:
        if self._cancel is not None and self._cancel.is_set():
            return _STATEMENT_CANCELLED
        if self._deadline is not None and time.monotonic() > self._deadline:
            return _STATEMENT_TIMEOUT
        return None

    def _progress(self) -> int:
        return 1 if self._stop_reason() is not None else 0

    def _check_budget(self) -> None:
        reason = self._stop_reason()
        if reason is not None:
            raise _fns.CatalogueFunctionError(reason, sqlstate="57014")

    def _stop_if_due(self) -> None:
        reason = self._stop_reason()
        if reason is not None:
            raise CatalogueQueryError(reason, "57014")

    @contextmanager
    def _statement_budget(self, deadline: float | None, cancel: threading.Event | None):
        """Hold one statement's deadline and cancel for its whole local run:
        translation, SQLite, the Python functions it calls and the conversion
        of its result. It stops at once if the deadline has already passed or
        the cancel is already set."""
        self._deadline = deadline
        self._cancel = cancel
        _fns.set_statement_check(self._check_budget)
        try:
            self._stop_if_due()
            yield
            self._stop_if_due()
        finally:
            self._deadline = None
            self._cancel = None
            _fns.set_statement_check(None)

    def interrupt(self) -> None:
        """Abort the statement running on this catalogue, if any."""
        try:
            self._conn.interrupt()
        except sqlite3.ProgrammingError:
            pass  # already closed

    # -------------------------------------------------------------------
    # reg* input / output (``'pg_class'::regclass``, ``oid::regtype::text``)
    # -------------------------------------------------------------------
    def _reg_names(self, reg_name: str) -> dict[int, str]:
        """OID -> name map a reg* type's output function reads."""
        cached = self._lookup_cache.get(reg_name)
        if cached is not None:
            return cached
        layout = _layout.load_layout()
        names: dict[int, str] = {}
        if reg_name == "regclass":
            for relation in layout.relations.values():
                names[relation.oid] = (
                    relation.name if relation.schema == "pg_catalog"
                    else f"{relation.schema}.{relation.name}"
                )
            def qualify(schema: str, relname: str) -> str:
                # regclass output is schema-qualified unless on the search path
                if schema == "public":
                    return _fns.quote_ident(relname)
                return f"{_fns.quote_ident(schema)}.{_fns.quote_ident(relname)}"

            for i, name in enumerate(self._model_names):
                schema = self._schema_for(name)[1]
                names[_TABLE_OID_BASE + i] = qualify(schema, name)
                if self._key_positions(name):
                    names[_TABLE_OID_BASE + i + 100000] = qualify(schema, f"{name}_pkey")
            for vi, (view_name, _cols) in enumerate(self._INFO_VIEWS):
                names[_INFO_VIEW_OID_BASE + vi] = qualify("info", view_name)
        elif reg_name in ("regtype",):
            names = {oid: _format_type_name(oid, None) for oid in _TYPE_OID_TO_NAME}
            for row in self._row_type_rows():
                names[int(row["oid"])] = self._format_type(int(row["oid"]), None)
        elif reg_name in ("regproc", "regprocedure"):
            names = {int(row[0]): row[1] for row in layout.proc_rows}
        elif reg_name == "regnamespace":
            names = {oid: name for name, oid in layout.namespaces.items()}
            names.update({PUBLIC_SCHEMA_OID: "public", _INFO_SCHEMA_OID: "info"})
            names.update({oid: slug for slug, oid in self._project_schema_oid.items()})
        elif reg_name == "regrole":
            names = {10: self._session_user}
        self._lookup_cache[reg_name] = names
        return names

    def _to_reg(self, reg_name: str):
        """``to_regclass`` & co: the OID, or NULL when the name is unknown."""
        reg_in = self._reg_in(reg_name)

        def to_reg(text):
            try:
                return reg_in(text)
            except _fns.CatalogueFunctionError:
                return None
        return to_reg

    # -------------------------------------------------------------------
    # Lookups for the helper functions (same producers as the tables)
    # -------------------------------------------------------------------
    def _relations(self) -> dict[int, tuple[str, int, str]]:
        """OID -> (relname, namespace OID, relkind) of every relation listed."""
        cached = self._lookup_cache.get("_relations")
        if cached is not None:
            return cached
        layout = _layout.load_layout()
        relations: dict[int, tuple[str, int, str]] = {}
        for relation in layout.relations.values():
            namespace = layout.namespaces.get(relation.schema, 11)
            relations[relation.oid] = (relation.name, namespace, relation.kind)
        for i, name in enumerate(self._model_names):
            namespace = self._schema_for(name)[0]
            relations[_TABLE_OID_BASE + i] = (name, namespace, "r")
            if self._key_positions(name):
                relations[_TABLE_OID_BASE + i + 100000] = (f"{name}_pkey", namespace, "i")
        for vi, (view_name, _cols) in enumerate(self._INFO_VIEWS):
            relations[_INFO_VIEW_OID_BASE + vi] = (view_name, _INFO_SCHEMA_OID, "v")
        self._lookup_cache["_relations"] = relations
        return relations

    def _description(self, oid, classoid, subid):
        if oid is None or subid is None:
            return None
        descriptions = self._lookup_cache.get("_descriptions")
        if descriptions is None:
            descriptions = {
                (oid_, _PG_NAMESPACE_CLASS_OID, 0): text
                for oid_, text in _STATIC_NAMESPACE_DESCRIPTIONS
            }
            for row in self._description_rows():
                descriptions[(row["objoid"], row["classoid"], row["objsubid"])] = row["description"]
            self._lookup_cache["_descriptions"] = descriptions
        if classoid is None:
            return next(
                (text for (o, _c, sub), text in descriptions.items() if o == int(oid) and sub == int(subid)),
                None,
            )
        return descriptions.get((int(oid), int(classoid), int(subid)))

    def _obj_description(self, oid, catalog=None):
        """``obj_description(oid [, catalog_name])``."""
        classoid = None
        if catalog is not None:
            classoid = self._to_reg("regclass")(catalog)
            if classoid is None:
                return None
        return self._description(oid, classoid, 0)

    def _attribute_names(self, relid: int) -> list[str]:
        index = int(relid) - _TABLE_OID_BASE
        if 0 <= index < len(self._model_names):
            return [c.get("name", f"col{n}") for n, c in
                    enumerate(self._table_columns.get(self._model_names[index], []), start=1)]
        if 0 <= index - 100000 < len(self._model_names):
            name = self._model_names[index - 100000]
            columns = self._table_columns.get(name, [])
            return [columns[pos - 1].get("name", f"col{pos}") for pos in self._key_positions(name)]
        return []

    def _qualified_relation(self, oid: int) -> str | None:
        return self._reg_names("regclass").get(int(oid))

    def _constraint_definition(self, oid, _pretty=None):
        """``pg_get_constraintdef(oid [, pretty])``."""
        if oid is None:
            return None
        row = next((r for r in self._constraint_rows() if r["oid"] == int(oid)), None)
        if row is None:
            return None
        names = self._attribute_names(row["conrelid"])
        keys = ", ".join(_fns.quote_ident(names[k - 1]) for k in _fns.parse_array(row["conkey"]))
        if row["contype"] == "p":
            return f"PRIMARY KEY ({keys})"
        target_names = self._attribute_names(row["confrelid"])
        target_keys = ", ".join(
            _fns.quote_ident(target_names[k - 1]) for k in _fns.parse_array(row["confkey"])
        )
        target = self._qualified_relation(row["confrelid"])
        return f"FOREIGN KEY ({keys}) REFERENCES {target}({target_keys})"

    def _index_definition(self, oid, column=0, _pretty=None):
        """``pg_get_indexdef(oid [, column, pretty])``."""
        if oid is None:
            return None
        relation = self._relations().get(int(oid))
        if relation is None or relation[2] != "i":
            return None
        names = self._attribute_names(int(oid))
        if column not in (None, 0):
            position = int(column)
            return _fns.quote_ident(names[position - 1]) if 0 < position <= len(names) else ""
        table_oid = int(oid) - 100000
        keys = ", ".join(_fns.quote_ident(n) for n in names)
        table = self._qualified_relation(table_oid)
        schema = self._reg_names("regnamespace").get(relation[1], "public")
        qualified = table if "." in (table or "") or schema == "public" else f"{_fns.quote_ident(schema)}.{table}"
        return f"CREATE UNIQUE INDEX {_fns.quote_ident(relation[0])} ON {qualified} USING btree ({keys})"

    def _relation_is_publishable(self, oid):
        """``pg_relation_is_publishable``: a permanent ordinary table outside
        the system schemas (the listed model relations)."""
        if oid is None:
            return None
        relation = self._relations().get(int(oid))
        if relation is None:
            return None
        return 1 if relation[2] == "r" and int(oid) >= _TABLE_OID_BASE else 0

    def _table_is_visible(self, oid):
        """``pg_table_is_visible``: the relation's schema is on the search path."""
        if oid is None:
            return None
        relation = self._relations().get(int(oid))
        if relation is None:
            return None
        return 1 if relation[1] in (11, PUBLIC_SCHEMA_OID) else 0

    def _function_is_visible(self, oid):
        if oid is None:
            return None
        if int(oid) in self._reg_names("regproc"):
            return 1
        return 1 if 210000 < int(oid) <= 210006 else None

    def _privilege_check(self, kind: str):
        """``has_<kind>_privilege([user,] object [, column], privilege)``."""
        object_kind = "column" if kind == "column" else (
            "table" if kind in ("table", "any_column") else kind
        )
        arity_without_user = 3 if kind == "column" else 2

        def check(*args):
            if len(args) > arity_without_user:
                args = args[1:]  # the user: the gateway's session user
            obj, privilege = args[0], args[-1]
            if obj is None or privilege is None:
                return None
            if not self._privilege_object_exists(kind, obj):
                return None
            if kind == "column" and not self._column_exists(obj, args[1]):
                return None
            return _fns.privilege_granted(
                "table" if kind == "any_column" else object_kind, privilege,
            )
        return check

    def _privilege_object_exists(self, kind: str, obj) -> bool:
        """An OID that names nothing gives NULL; an unknown name is an error."""
        by_oid = isinstance(obj, int) or str(obj).isdigit()
        if kind in ("table", "any_column", "column", "sequence"):
            if by_oid:
                return int(obj) in self._relations()
            self._reg_in("regclass")(obj)
            return True
        if kind == "schema":
            names = self._reg_names("regnamespace")
            if by_oid:
                return int(obj) in names
            if str(obj) not in names.values():
                raise _fns.CatalogueFunctionError(f'schema "{obj}" does not exist')
            return True
        if kind == "database":
            if by_oid:
                return int(obj) == 1
            if str(obj) != self._tenant_slug:
                raise _fns.CatalogueFunctionError(f'database "{obj}" does not exist')
            return True
        if kind == "function":
            return self._function_is_visible(int(obj)) is not None if by_oid else True
        if kind == "type":
            if by_oid:
                return int(obj) in _TYPE_OID_TO_NAME
            self._reg_in("regtype")(obj)
            return True
        return True

    def _column_exists(self, table, column) -> bool:
        relid = int(table) if isinstance(table, int) or str(table).isdigit() else self._reg_in("regclass")(table)
        names = self._attribute_names(relid)
        if isinstance(column, int) or str(column).isdigit():
            return 0 < int(column) <= len(names)
        if str(column) not in names:
            raise _fns.CatalogueFunctionError(f'column "{column}" of relation does not exist')
        return True

    def _reg_in(self, reg_name: str):
        def reg_in(text):
            if text is None:
                return None
            value = str(text).strip()
            if value.isdigit():
                return int(value)
            if reg_name == "regtype":
                oid = _catalogue_sql.type_oid_by_name(value)
                if oid is None:
                    # a listed relation's row type, spelled as format_type does
                    oid = next((o for o, n in self._reg_names("regtype").items() if n == value), None)
                if oid is None:
                    raise _fns.CatalogueFunctionError(f'type "{value}" does not exist')
                return oid
            schema, name = _fns.parse_qualified_name(value)
            if reg_name == "regclass":
                for oid, qualified in self._reg_names("regclass").items():
                    q_schema, q_name = _fns.parse_qualified_name(qualified)
                    if q_name == name and (schema is None or schema == (q_schema or "public")
                                           or (q_schema is None and schema == "pg_catalog")):
                        return oid
                raise _fns.CatalogueFunctionError(f'relation "{value}" does not exist')
            for oid, known in self._reg_names(reg_name).items():
                if known == name:
                    return oid
            kind = {"regnamespace": "schema", "regrole": "role"}.get(reg_name, "function")
            raise _fns.CatalogueFunctionError(f'{kind} "{value}" does not exist')
        return reg_in

    def _reg_out(self, reg_name: str):
        def reg_out(oid):
            if oid is None:
                return None
            if int(oid) == 0:
                return "-"
            return self._reg_names(reg_name).get(int(oid), str(oid))
        return reg_out

    def _convert_output(self, oid: int):
        """Text of a stored value for a result column of PostgreSQL type *oid*."""
        if oid == _OID_BOOL:
            return lambda v: None if v is None else ("t" if int(v) else "f")
        reg_name = _REG_TYPE_BY_OID.get(oid)
        if reg_name is not None:
            out = self._reg_out(reg_name)
            return lambda v: None if v is None else (out(v) if str(v).lstrip("-").isdigit() else str(v))
        return lambda v: None if v is None else str(v)

    # -------------------------------------------------------------------
    # Custom SQLite functions mimicking PG builtins
    # -------------------------------------------------------------------
    def _register_functions(self, conn: sqlite3.Connection) -> None:
        c = _GuardedFunctions(conn, self)

        c.create_function("tessallite_numeric", 1, _constant_numeric.numeric_value)
        c.create_function("tessallite_numeric", 3, _constant_numeric.numeric_value)
        c.create_function("tessallite_numeric_nonzero", 1, numeric_nonzero_divisor)
        for function_name, function in _constant_numeric.EXACT_FUNCTIONS.items():
            c.create_function(function_name, -1, function)

        conn.create_collation(_catalogue_sql.SQLITE_NUMERIC_COLLATION, _constant_numeric.numeric_collation)

        # PostgreSQL catalogue helper functions (Bug-10539 L4): PostgreSQL
        # semantics over the persona-bound catalogue this connection lists.
        c.create_function("pg_get_expr", 2, lambda expr, _relid: None if expr is None else str(expr))
        c.create_function("pg_get_expr", 3, lambda expr, _relid, _pretty: None if expr is None else str(expr))
        c.create_function("version", 0, _layout.reported_version_string)
        # F-001-05: PG scalar time functions used by driver / user probes.
        # SQLite has no native now()/current_timestamp() callables, so we
        # register them returning an ISO-8601 UTC timestamp.
        c.create_function("now", 0, lambda: _utc_now_iso())
        c.create_function("current_timestamp", 0, lambda: _utc_now_iso())
        c.create_function("tessallite_current_time", 0, _utc_current_time_iso)
        c.create_function("transaction_timestamp", 0, lambda: _utc_now_iso())
        c.create_function("statement_timestamp", 0, lambda: _utc_now_iso())
        c.create_function("clock_timestamp", 0, lambda: _utc_now_iso())
        c.create_function("current_schema", 0, lambda: "public")
        c.create_function("current_database", 0, lambda: self._tenant_slug)
        c.create_function("current_setting", 1, self._current_setting)
        c.create_function("current_setting", 2, self._current_setting)
        c.create_function(
            "pg_get_userbyid", 1, lambda oid: _pg_get_userbyid(oid, self._session_user),
        )
        c.create_function("format_type", 2, self._format_type)
        c.create_function("obj_description", 1, self._obj_description)
        c.create_function("obj_description", 2, self._obj_description)
        c.create_function(
            "col_description", 2,
            lambda relid, attnum: self._description(relid, _PG_CLASS_CLASS_OID, attnum),
        )
        # no shared object (database, role, tablespace) carries a comment
        c.create_function("shobj_description", 2, lambda _oid, _catalog: None)
        c.create_function("pg_get_constraintdef", 1, self._constraint_definition)
        c.create_function("pg_get_constraintdef", 2, self._constraint_definition)
        c.create_function("pg_get_indexdef", 1, self._index_definition)
        c.create_function("pg_get_indexdef", 3, self._index_definition)
        for kind, arity in (
            ("table", 2), ("table", 3), ("schema", 2), ("schema", 3),
            ("database", 2), ("database", 3), ("any_column", 2), ("any_column", 3),
            ("column", 3), ("column", 4), ("function", 2), ("function", 3),
            ("type", 2), ("type", 3), ("sequence", 2), ("sequence", 3),
        ):
            c.create_function(f"has_{kind}_privilege", arity, self._privilege_check(kind))
        c.create_function("pg_table_is_visible", 1, self._table_is_visible)
        c.create_function("pg_type_is_visible", 1, self._type_is_visible)
        c.create_function("pg_function_is_visible", 1, self._function_is_visible)
        for kind in ("opclass", "operator", "collation", "conversion", "ts_config",
                     "ts_dict", "ts_parser", "ts_template", "statistics_obj", "opfamily"):
            # the catalogue lists no such object: an unknown OID gives NULL
            c.create_function(f"pg_{kind}_is_visible", 1, lambda _oid: None)
        c.create_function("pg_encoding_to_char", 1, _fns.pg_encoding_to_char)
        c.create_function("pg_char_to_encoding", 1, _fns.pg_char_to_encoding)
        c.create_function("array_to_string", 2, _fns.array_to_string)
        c.create_function("array_to_string", 3, _fns.array_to_string)
        c.create_function("array_upper", 2, _fns.array_upper)
        c.create_function("array_lower", 2, _fns.array_lower)
        c.create_function("array_length", 2, _fns.array_length)
        c.create_function("cardinality", 1, _fns.cardinality)
        c.create_function("quote_ident", 1, _fns.quote_ident)
        c.create_function("quote_literal", 1, _fns.quote_literal)
        c.create_function("pg_size_pretty", 1, _fns.pg_size_pretty)
        for reg_name, function in (
            ("regclass", "to_regclass"), ("regtype", "to_regtype"),
            ("regproc", "to_regproc"), ("regnamespace", "to_regnamespace"),
            ("regrole", "to_regrole"),
        ):
            c.create_function(function, 1, self._to_reg(reg_name))
        # Sizes: the catalogue holds no storage; every relation is empty here.
        c.create_function("pg_total_relation_size", 1, lambda _oid: 0)
        c.create_function("pg_relation_size", -1, lambda *_args: 0)
        c.create_function("pg_table_size", 1, lambda _oid: 0)
        # usage statistics: nothing is scanned in the catalogue
        c.create_function("pg_stat_get_numscans", 1, lambda _oid: 0)
        c.create_function("pg_indexes_size", 1, lambda _oid: 0)
        c.create_function("pg_get_viewdef", -1, lambda *_args: "")
        # no extended statistics object exists: NULL, as for an unknown OID
        c.create_function("pg_get_statisticsobjdef_columns", 1, lambda _oid: None)
        # no trigger / rule exists: NULL, as for an unknown OID
        c.create_function("pg_get_triggerdef", 1, lambda _oid: None)
        c.create_function("pg_get_triggerdef", 2, lambda _oid, _pretty: None)
        c.create_function("pg_get_ruledef", 1, lambda _oid: None)
        c.create_function("pg_get_ruledef", 2, lambda _oid, _pretty: None)
        c.create_function("pg_relation_is_publishable", 1, self._relation_is_publishable)
        c.create_function("pg_get_partkeydef", 1, lambda _oid: None)
        c.create_function("pg_tablespace_location", 1, lambda _oid: "")
        c.create_function("pg_get_serial_sequence", 2, lambda _t, _c: None)
        c.create_function("pg_get_function_result", 1, lambda _oid: "")
        c.create_function("pg_get_function_arguments", 1, lambda _oid: "")
        c.create_function("pg_get_function_identity_arguments", 1, lambda _oid: "")
        c.create_function("session_user_fn", 0, lambda: self._session_user)
        # Bug-10539: functions the sqlglot translation emits
        # (shared.sqlglot_pg_catalogue); PostgreSQL semantics.
        c.create_function("pg_regex_match", 3, _fns.pg_regex_match)
        c.create_function("pg_array", -1, _fns.pg_array)
        c.create_function("pg_array_element", 2, _fns.pg_array_element)
        c.create_function("pg_array_contains", 2, _fns.pg_array_contains)
        c.create_function("pg_array_json", 1, _fns.pg_array_json)
        c.create_function("pg_series_json", 3, _fns.pg_series_json)
        c.create_function("pg_json_build_object", -1, _fns.pg_json_build_object)
        c.create_function("pg_bool_text", 1, _fns.pg_bool_text)
        c.create_function("pg_array_cat", 4, _fns.pg_array_cat)
        c.create_aggregate("pg_array_agg", 1, _fns.PgArrayAgg)
        c.create_aggregate("array_agg", 1, _fns.PgArrayAgg)
        # no relation is partitioned: its ancestors are the relation itself
        c.create_function("pg_partition_ancestors", 1, lambda relid: relid)
        c.create_function("current_schemas", 1, _current_schemas)
        for reg_name in _REG_TYPE_NAMES:
            c.create_function(f"pg_{reg_name}_in", 1, self._reg_in(reg_name))
            c.create_function(f"pg_{reg_name}_out", 1, self._reg_out(reg_name))

    # -------------------------------------------------------------------
    # DDL: create all catalogue tables
    # -------------------------------------------------------------------
    def reported_setting(self, name: str) -> tuple[str, str] | None:
        found = _layout.setting(name)
        if found is None:
            return None
        label, value = found
        return label, self._session_settings.get(label, value)

    def _current_setting(self, name, missing_ok=False):
        if name is None:
            return None
        found = self.reported_setting(str(name))
        if found is None and not missing_ok:
            raise _fns.CatalogueFunctionError(
                f'unrecognized configuration parameter "{name}"', sqlstate="42704",
            )
        return found[1] if found else None

    def set_application_name(self, value: str) -> None:
        with self._conn_rw:
            self._conn_rw.execute(
                "UPDATE pg_settings SET setting = ? WHERE name = 'application_name'", (value,),
            )
        self._session_settings["application_name"] = value

    def _create_tables(self, conn: sqlite3.Connection) -> None:
        _copy_template(conn)
        conn.executemany(
            "UPDATE pg_settings SET setting = ?, reset_val = ? WHERE name = ?",
            [(value, value, name) for name, value in self._session_settings.items()],
        )
        conn.execute(
            "UPDATE pg_settings SET min_val = setting, max_val = setting, boot_val = setting "
            "WHERE name = 'max_identifier_length'",
        )
        conn.execute(
            "UPDATE pg_type SET typlen = ? WHERE oid = 19",
            (int(self._session_settings["max_identifier_length"]) + 1,),
        )
        conn.execute("UPDATE pg_roles SET rolname = ? WHERE oid = 10", (self._session_user,))
        conn.execute("UPDATE pg_user SET usename = ? WHERE usesysid = 10", (self._session_user,))

    # -------------------------------------------------------------------
    # Populate tables from model metadata
    # -------------------------------------------------------------------
    def _populate(self, conn: sqlite3.Connection) -> None:
        # Settings, built-in types, pg_proc, roles, tablespace, keywords and
        # the system namespaces come with the template (_template_database).
        self._populate_pg_namespace(conn)
        self._populate_pg_database(conn)
        self._populate_pg_class(conn)
        self._populate_pg_attribute(conn)
        self._populate_pg_description(conn)
        self._populate_pg_index(conn)
        self._populate_pg_constraint(conn)
        batch = _BatchedInserts(conn)
        self._populate_information_schema(batch)
        self._populate_info_views(batch)
        batch.flush()
        self._populate_pg_tables(conn)
        _insert_rows(conn, "pg_type", self._row_type_rows())
        conn.commit()

    def _populate_pg_namespace(self, c: sqlite3.Connection) -> None:
        # One namespace per project slug
        _insert_rows(c, "pg_namespace", [
            {"oid": oid, "nspname": slug, "nspowner": 10}
            for slug, oid in self._project_schema_oid.items()
        ])

    def _populate_pg_database(self, c: sqlite3.Connection) -> None:
        _insert_rows(c, "pg_database", [{
            "oid": 1, "datname": self._tenant_slug, "datdba": 10, "encoding": 6,
            "datlocprovider": "c", "datistemplate": "f", "datallowconn": "t",
            "datconnlimit": -1, "datfrozenxid": 0, "datminmxid": 1,
            "dattablespace": 1663, "datcollate": "en_US.UTF-8",
            "datctype": "en_US.UTF-8",
        }])

    def _schema_for(self, table_name: str) -> tuple[int, str]:
        """Return (namespace_oid, schema_name) for a table."""
        slug = self._table_project_slug.get(table_name)
        if slug and slug in self._project_schema_oid:
            return self._project_schema_oid[slug], slug
        return PUBLIC_SCHEMA_OID, "public"

    def _key_positions(self, table_name: str) -> list[int]:
        return [
            pos for pos, col in enumerate(self._table_columns.get(table_name, []), start=1)
            if col.get("is_primary_key")
        ]

    def _populate_pg_class(self, c: sqlite3.Connection) -> None:
        if len(self._model_names) > 80000:
            logger.error(
                "Catalogue OID space at risk: %d tables exceed the safe "
                "range (80000). Index/constraint OIDs may collide.",
                len(self._model_names),
            )
        rows = []
        for i, name in enumerate(self._model_names):
            oid = _TABLE_OID_BASE + i
            ns_oid, _ns_name = self._schema_for(name)
            cols = self._table_columns.get(name, [])
            keys = self._key_positions(name)
            rows.append({
                "oid": oid, "relname": name, "relnamespace": ns_oid,
                "reltype": oid + _ROW_TYPE_OFFSET, "reloftype": 0, "relowner": 10,
                "relam": _HEAP_AM_OID,
                "relpages": 0, "reltuples": self._table_row_estimates.get(name) or 0,
                "relhasindex": "t" if keys else "f", "relisshared": "f",
                "relpersistence": "p", "relkind": "r", "relnatts": len(cols),
                "relchecks": 0, "relhasrules": "f", "relhastriggers": "f",
                "relhassubclass": "f", "relrowsecurity": "f",
                "relforcerowsecurity": "f", "relispopulated": "t",
                "relreplident": "d", "relispartition": "f",
                "relfrozenxid": 0, "relminmxid": 1,
            })
            if keys:
                # The primary-key index of a listed relation (pgjdbc
                # getPrimaryKeys / getIndexInfo join pg_class for its name).
                rows.append({
                    "oid": oid + 100000, "relname": f"{name}_pkey",
                    "relnamespace": ns_oid, "reltype": 0, "reloftype": 0,
                    "relowner": 10, "relam": _BTREE_AM_OID, "relpages": 0,
                    "reltuples": 0, "relhasindex": "f", "relisshared": "f",
                    "relpersistence": "p", "relkind": "i", "relnatts": len(keys),
                    "relchecks": 0, "relhasrules": "f", "relhastriggers": "f",
                    "relhassubclass": "f", "relrowsecurity": "f",
                    "relforcerowsecurity": "f", "relispopulated": "t",
                    "relreplident": "n", "relispartition": "f",
                    "relfrozenxid": 0, "relminmxid": 0,
                })
        _insert_rows(c, "pg_class", rows)

    def _populate_pg_attribute(self, c: sqlite3.Connection) -> None:
        rows = []
        for i, tname in enumerate(self._model_names):
            toid = _TABLE_OID_BASE + i
            for attnum, col in enumerate(self._table_columns.get(tname, []), start=1):
                data_type = col.get("data_type") or "text"
                oid = _type_oid(data_type)
                rows.append(_attribute_row(
                    toid, attnum, col.get("name", f"col{attnum}"), oid,
                    _numeric_typmod(data_type, oid),
                ))
            # PostgreSQL's system columns of a table (attnum < 0)
            for attnum, name, type_oid in _SYSTEM_COLUMNS:
                rows.append(_attribute_row(toid, attnum, name, type_oid) | {
                    "attnotnull": "t", "attlen": 4 if type_oid != 27 else 6,
                    "attbyval": "t" if type_oid != 27 else "f",
                    "attstorage": "p", "attalign": "i" if type_oid != 27 else "s",
                })
            keys = self._key_positions(tname)
            cols = self._table_columns.get(tname, [])
            for keyno, pos in enumerate(keys, start=1):
                col = cols[pos - 1]
                data_type = col.get("data_type") or "text"
                oid = _type_oid(data_type)
                rows.append(_attribute_row(
                    toid + 100000, keyno, col.get("name", f"col{pos}"), oid,
                    _numeric_typmod(data_type, oid),
                ))
        _insert_rows(c, "pg_attribute", rows)

    def _column_comment(self, table_name: str, col: dict) -> str | None:
        """A column's COMMENT: display name, description and trust footer."""
        display_name = col.get("display_name") or col.get("name", "")
        description_text = col.get("description") or ""
        if display_name and display_name != col.get("name") and description_text:
            comment = f"{display_name} — {description_text}"
        elif display_name and display_name != col.get("name"):
            comment = display_name
        else:
            comment = description_text or None
        trust_footer = build_trust_footer(self._table_trust_meta.get(table_name))
        if trust_footer:
            comment = f"{comment}\n{trust_footer}" if comment else trust_footer
        return comment

    def _description_rows(self) -> list[dict]:
        """pg_description rows (comments) of the listed objects.

        The one source of the ``pg_description`` table and of
        ``obj_description`` / ``col_description``.
        """
        rows = [
            {"objoid": oid, "classoid": _PG_NAMESPACE_CLASS_OID, "objsubid": 0,
             "description": f"Tessallite project: {slug}"}
            for slug, oid in self._project_schema_oid.items()
        ]
        for i, name in enumerate(self._model_names):
            oid = _TABLE_OID_BASE + i
            desc = self._table_descriptions.get(name)
            if desc:
                rows.append({"objoid": oid, "classoid": _PG_CLASS_CLASS_OID,
                             "objsubid": 0, "description": desc})
            for attnum, col in enumerate(self._table_columns.get(name, []), start=1):
                comment = self._column_comment(name, col)
                if comment:
                    rows.append({"objoid": oid, "classoid": _PG_CLASS_CLASS_OID,
                                 "objsubid": attnum, "description": comment})
        for vi, (view_name, _cols) in enumerate(self._INFO_VIEWS):
            rows.append({"objoid": _INFO_VIEW_OID_BASE + vi, "classoid": _PG_CLASS_CLASS_OID,
                         "objsubid": 0, "description": f"Tessallite trust signal: {view_name}"})
        return rows

    def _row_type_rows(self) -> list[dict]:
        """pg_type rows of the listed relations' row types and their arrays.

        PostgreSQL creates both for every table and view; pgjdbc getUDTs and
        getTypeInfo list them. Cloned from the built-in ``record`` / ``_record``
        rows, so the I/O functions are PostgreSQL's.
        """
        builtin = _type_rows_by_oid()
        record, record_array = builtin[2249], builtin[2287]
        rows = []
        for oid, (relname, namespace, kind) in self._relations().items():
            if oid < _TABLE_OID_BASE or kind not in ("r", "v"):
                continue
            row_type = {
                k: v for k, v in record.items() if k != "nspname"
            } | {
                "oid": oid + _ROW_TYPE_OFFSET, "typname": relname, "typnamespace": namespace,
                "typtype": "c", "typcategory": "C", "typispreferred": "f", "typrelid": oid,
                "typarray": oid + _ROW_ARRAY_TYPE_OFFSET,
            }
            array_type = {
                k: v for k, v in record_array.items() if k != "nspname"
            } | {
                "oid": oid + _ROW_ARRAY_TYPE_OFFSET, "typname": f"_{relname}",
                "typnamespace": namespace, "typelem": oid + _ROW_TYPE_OFFSET,
                "typtype": "b",  # an array of a row type is a base type ('_record' is a pseudo-type)
            }
            rows.extend([row_type, array_type])
        return rows

    def _type_row(self, oid: int) -> dict | None:
        """A pg_type row by OID: built-in, or a listed relation's row type."""
        row = _type_rows_by_oid().get(int(oid))
        if row is not None:
            return row
        types = self._lookup_cache.get("_row_types")
        if types is None:
            namespaces = self._reg_names("regnamespace")
            types = {}
            for row in self._row_type_rows():
                types[int(row["oid"])] = dict(row, nspname=namespaces.get(int(row["typnamespace"])))
            self._lookup_cache["_row_types"] = types
        return types.get(int(oid))

    def _type_is_visible(self, oid):
        """``pg_type_is_visible``: the type's schema is on the search path."""
        if oid is None:
            return None
        row = self._type_row(oid)
        if row is None:
            return None
        return 1 if row.get("nspname") in ("pg_catalog", "public") else 0

    def _format_type(self, oid, typmod):
        if oid is None:
            return None
        if self._type_row(oid) is None:
            return "???"
        if int(oid) in _type_rows_by_oid():
            return _format_type_name(oid, typmod)
        types = dict(_type_rows_by_oid())
        types.update(self._lookup_cache["_row_types"])
        return _fns.format_type(oid, typmod, types)

    def _populate_pg_description(self, c: sqlite3.Connection) -> None:
        _insert_rows(c, "pg_description", self._description_rows())

    def _populate_pg_index(self, c: sqlite3.Connection) -> None:
        rows = []
        for i, tname in enumerate(self._model_names):
            table_oid = _TABLE_OID_BASE + i
            keys = self._key_positions(tname)
            if not keys:
                continue
            zeros = " ".join("0" for _ in keys)
            rows.append({
                "indexrelid": table_oid + 100000, "indrelid": table_oid,
                "indnatts": len(keys),
                # indnkeyatts (PostgreSQL 11+): key columns, read by pgjdbc
                # getPrimaryKeys (Jaspersoft Studio, Bug-10535).
                "indnkeyatts": len(keys),
                "indisunique": "t", "indnullsnotdistinct": "f", "indisprimary": "t",
                "indisexclusion": "f", "indimmediate": "t", "indisclustered": "f",
                "indisvalid": "t", "indcheckxmin": "f", "indisready": "t",
                "indislive": "t", "indisreplident": "f",
                "indkey": " ".join(str(pos) for pos in keys),
                "indcollation": zeros, "indclass": zeros, "indoption": zeros,
            })
        _insert_rows(c, "pg_index", rows)

    def _populate_pg_constraint(self, c: sqlite3.Connection) -> None:
        _insert_rows(c, "pg_constraint", self._constraint_rows())

    def _constraint_rows(self) -> list[dict]:
        """pg_constraint rows: the one source of the table and of
        ``pg_get_constraintdef``."""
        oid_map = {
            name: _TABLE_OID_BASE + i
            for i, name in enumerate(self._model_names)
        }
        rows = []
        # Primary key constraints
        for i, tname in enumerate(self._model_names):
            table_oid = _TABLE_OID_BASE + i
            keys = self._key_positions(tname)
            if keys:
                rows.append(_constraint_row(
                    oid=table_oid + 200000, conname=f"{tname}_pkey", contype="p",
                    connamespace=self._schema_for(tname)[0], conrelid=table_oid,
                    conindid=table_oid + 100000, conkey=keys,
                ))
        # Foreign key constraints
        for tname, ordinal, target_name, source_pos, target_pos in self._resolved_foreign_keys():
            source_oid = oid_map[tname]
            target_oid = oid_map[target_name]
            rows.append(_constraint_row(
                oid=source_oid + 300000 + ordinal, conname=f"{tname}_fkey_{ordinal}",
                contype="f", connamespace=self._schema_for(tname)[0],
                conrelid=source_oid,
                conindid=target_oid + 100000 if self._key_positions(target_name) else 0,
                conkey=[source_pos], confrelid=target_oid, confkey=[target_pos],
            ))
        return rows

    def _resolved_foreign_keys(self):
        """``(table, ordinal, target table, column position, target position)``
        of each declared foreign key whose tables and columns are in the model.
        The ordinal numbers the table's declared keys, so a constraint keeps its
        name ``<table>_fkey_<n>`` in every catalogue relation."""
        for tname, fks in self._table_foreign_keys.items():
            if tname not in self._model_names:
                continue
            source_cols = self._table_columns.get(tname, [])
            for ordinal, fk in enumerate(fks, start=1):
                target_name = fk["foreign_table_name"]
                if target_name not in self._model_names:
                    continue
                source_pos = next((
                    idx for idx, col in enumerate(source_cols, start=1)
                    if col.get("name") == fk["column_name"]
                ), None)
                target_pos = next((
                    idx for idx, col in enumerate(
                        self._table_columns.get(target_name, []), start=1,
                    )
                    if col.get("name") == fk["foreign_column_name"]
                ), None)
                if source_pos is None or target_pos is None:
                    continue
                yield tname, ordinal, target_name, source_pos, target_pos

    def _populate_information_schema(self, c: sqlite3.Connection) -> None:
        db = self._tenant_slug

        # schemata (7 cols)
        for sname in ["public", "info"] + list(self._project_schema_oid):
            c.execute(
                "INSERT INTO information_schema_schemata VALUES "
                "(?, ?, ?, ?, ?, ?, ?)",
                (db, sname, db, None, None, None, None),
            )

        # tables (12 cols)
        for name in self._model_names:
            _ns_oid, schema = self._schema_for(name)
            c.execute(
                "INSERT INTO information_schema_tables VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (db, schema, name, "BASE TABLE",
                 None, None, None, None, None, "YES", "NO", None),
            )

        # columns (44 cols)
        for tname in self._model_names:
            _ns_oid, schema = self._schema_for(tname)
            for ordinal, col in enumerate(
                self._table_columns.get(tname, []), start=1,
            ):
                dt = col.get("data_type") or "text"
                oid = _type_oid(dt)
                pg_type = _TYPE_OID_TO_NAME.get(oid, dt)
                nprecision, nscale = _numeric_metadata(dt, oid)
                if oid == _OID_NUMERIC and nscale is not None:
                    # PostgreSQL's information_schema exposes the packed scale bits.
                    nscale = str(int(nscale) & _fns.NUMERIC_TYPMOD_SCALE_MASK)
                # Bug-12843: a primary-key column is never null in PostgreSQL.
                is_nullable = (
                    "NO" if col.get("is_primary_key")
                    or not col.get("is_nullable", True) else "YES"
                )
                c.execute(
                    "INSERT INTO information_schema_columns VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (db, schema, tname,
                     col.get("name", f"col{ordinal}"),
                     ordinal, None, is_nullable, _information_schema_data_type(pg_type, oid),
                     None, None, nprecision, (10 if oid == _OID_NUMERIC else 2) if nprecision else None,
                     nscale, None, None, None,
                     None, None, None, None, None, None,
                     None, None, None,
                     db, "pg_catalog", pg_type,
                     None, None, None, None, str(ordinal),
                     "NO", "NO",
                     None, None, None, None, None, "NO",
                     "NEVER", None, "YES"),
                )

        # table_constraints (11 cols)
        for tname in self._model_names:
            _ns_oid, schema = self._schema_for(tname)
            key_cols = [
                col for col in self._table_columns.get(tname, [])
                if col.get("is_primary_key")
            ]
            if key_cols:
                c.execute(
                    "INSERT INTO information_schema_table_constraints VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (db, schema, f"{tname}_pkey",
                     db, schema, tname, "PRIMARY KEY",
                     "NO", "NO", "YES", None),
                )
                for ordinal, col in enumerate(key_cols, start=1):
                    c.execute(
                        "INSERT INTO information_schema_key_column_usage "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (db, schema, f"{tname}_pkey",
                         db, schema, tname,
                         col.get("name", ""), ordinal, None),
                    )

        # Foreign keys: referential_constraints (9 cols), and, as in PostgreSQL,
        # the constraint in table_constraints and its column in
        # key_column_usage. Bug-12842: Power BI's PostgreSQL navigator joins
        # referential_constraints to key_column_usage on both sides to import
        # relationships; without the foreign-key side it imported none.
        for tname, ordinal, ftable, source_pos, target_pos in self._resolved_foreign_keys():
            _ns_oid, schema = self._schema_for(tname)
            _fns_oid, fschema = self._schema_for(ftable)
            fk_name = f"{tname}_fkey_{ordinal}"
            column = self._table_columns[tname][source_pos - 1].get("name", "")
            target_keys = self._key_positions(ftable)
            position_in_key = (
                target_keys.index(target_pos) + 1 if target_pos in target_keys else None
            )
            c.execute(
                "INSERT INTO information_schema_referential_constraints "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (db, schema, fk_name,
                 db, fschema, f"{ftable}_pkey",
                 "NONE", "NO ACTION", "NO ACTION"),
            )
            c.execute(
                "INSERT INTO information_schema_table_constraints VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (db, schema, fk_name, db, schema, tname, "FOREIGN KEY",
                 "NO", "NO", "YES", None),
            )
            c.execute(
                "INSERT INTO information_schema_key_column_usage "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (db, schema, fk_name, db, schema, tname, column, 1, position_in_key),
            )

        # character_sets (8 cols)
        c.execute(
            "INSERT INTO information_schema_character_sets VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?)",
            (db, "public", "UTF8", "UCS", "UTF8", db, "public", "en_US.UTF-8"),
        )

    # Info view definitions for catalogue discovery registration.
    _INFO_VIEWS: list[tuple[str, list[tuple[str, str]]]] = [
        ("model_freshness", [
            ("model_name", "text"), ("measure_name", "text"),
            ("last_refreshed_at", "text"), ("source_system", "text"),
        ]),
        ("model_lineage", [
            ("model_name", "text"), ("object_type", "text"),
            ("object_name", "text"), ("source_table", "text"),
            ("source_column", "text"),
        ]),
        ("model_owners", [
            ("model_name", "text"), ("owner_user_email", "text"),
            ("owner_team", "text"),
        ]),
    ]

    def _populate_info_views(self, c: sqlite3.Connection) -> None:
        """Populate info_model_freshness, info_model_lineage, info_model_owners
        and register them in information_schema_tables, pg_class, and pg_tables
        so they are discoverable by DBeaver and other JDBC clients.
        """
        db = self._tenant_slug

        # Register each info view in discovery catalogues.
        info_view_oid_base = _INFO_VIEW_OID_BASE
        for vi, (view_name, view_cols) in enumerate(self._INFO_VIEWS):
            view_oid = info_view_oid_base + vi
            # information_schema_tables (12 cols)
            c.execute(
                "INSERT INTO information_schema_tables VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (db, "info", view_name, "VIEW",
                 None, None, None, None, None, "NO", "NO", None),
            )
            # pg_class (relkind='v' for view)
            _insert_rows(c, "pg_class", [{
                "oid": view_oid, "relname": view_name, "relnamespace": _INFO_SCHEMA_OID,
                "reltype": view_oid + _ROW_TYPE_OFFSET, "reloftype": 0, "relowner": 10, "relam": 0,
                "relpages": 0, "reltuples": 0, "relhasindex": "f",
                "relisshared": "f", "relpersistence": "p", "relkind": "v",
                "relnatts": len(view_cols), "relchecks": 0, "relhasrules": "f",
                "relhastriggers": "f", "relhassubclass": "f",
                "relrowsecurity": "f", "relforcerowsecurity": "f",
                "relispopulated": "t", "relreplident": "d", "relispartition": "f",
                "relfrozenxid": 0, "relminmxid": 1,
            }])
            # pg_attribute for each column of the info view
            _insert_rows(c, "pg_attribute", [
                _attribute_row(view_oid, attnum, col_name, _type_oid(col_type))
                for attnum, (col_name, col_type) in enumerate(view_cols, start=1)
            ])
            # pg_tables
            _insert_rows(c, "pg_tables", [{
                "schemaname": "info", "tablename": view_name, "tableowner": self._session_user,
                "tablespace": None, "hasindexes": "f", "hasrules": "f",
                "hastriggers": "f", "rowsecurity": "f",
            }])
            # information_schema_columns (44 cols — pad with NULLs)
            for ordinal, (col_name, col_type) in enumerate(view_cols, start=1):
                oid = _type_oid(col_type)
                pg_type = _TYPE_OID_TO_NAME.get(oid, col_type)
                c.execute(
                    "INSERT INTO information_schema_columns VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (db, "info", view_name, col_name,
                     ordinal, None, "YES", _information_schema_data_type(pg_type, oid), None, None,
                     None, None, None, None, None, None,
                     None, None, None, None, None, None,
                     None, None, None,
                     db, "pg_catalog", pg_type,
                     None, None, None, None, str(ordinal),
                     "NO", "NO",
                     None, None, None, None, None, "NO",
                     "NEVER", None, "YES"),
                )

        emitted: set[str] = set()
        for name in self._model_names:
            canonical = self._canonical_for(name)
            if canonical in emitted:
                continue
            emitted.add(canonical)
            trust = (
                self._table_trust_meta.get(name)
                or self._table_trust_meta.get(canonical)
                or {}
            )
            last = trust.get("last_refreshed_at") or ""
            source = trust.get("source_system") or ""
            owner = trust.get("owner") or ""

            # freshness: one row per measure
            for col in self._table_columns.get(name, []):
                if col.get("kind") != "measure":
                    continue
                c.execute(
                    "INSERT INTO info_model_freshness VALUES (?, ?, ?, ?)",
                    (canonical, col.get("name", ""),
                     str(last) if last else None,
                     str(source) if source else None),
                )

            # lineage: one row per column/measure. Bug-8106: the physical
            # source is reported only when the producer supplied it; otherwise
            # NULL (unknown), never the relation or semantic name in its place.
            for col in self._table_columns.get(name, []):
                kind = col.get("kind") or "column"
                c.execute(
                    "INSERT INTO info_model_lineage VALUES (?, ?, ?, ?, ?)",
                    (canonical, kind, col.get("name", ""),
                     col.get("source_table") or None,
                     col.get("source_column") or None),
                )

            # owners
            c.execute(
                "INSERT INTO info_model_owners VALUES (?, ?, ?)",
                (canonical, str(owner) if owner else None, None),
            )

    def _populate_pg_tables(self, c: sqlite3.Connection) -> None:
        """pg_tables view — used by some drivers instead of pg_class."""
        for name in self._model_names:
            _ns_oid, schema = self._schema_for(name)
            cols = self._table_columns.get(name, [])
            has_index = any(col.get("is_primary_key") for col in cols)
            _insert_rows(c, "pg_tables", [{
                "schemaname": schema, "tablename": name, "tableowner": self._session_user,
                "tablespace": None, "hasindexes": "t" if has_index else "f",
                "hasrules": "f", "hastriggers": "f", "rowsecurity": "f",
            }])

    def _canonical_for(self, name: str) -> str:
        if self._table_model_id:
            target_mid = self._table_model_id.get(name)
            if target_mid:
                siblings = [
                    cand for cand in self._model_names
                    if self._table_model_id.get(cand) == target_mid
                ]
                if siblings:
                    return min(siblings, key=len)
        best = name
        for base in self._model_names:
            if base == name or name.startswith(base + "_"):
                if len(base) < len(best):
                    best = base
        return best

    # -------------------------------------------------------------------
    # Public API: execute catalogue SQL
    # -------------------------------------------------------------------
    @staticmethod
    def _references_catalogue(sql: str) -> bool:
        """AST check: does *sql* genuinely reference catalogue objects?

        F-001-03: the routing decision is made from the parsed *table*
        references, not a substring of the raw text:

          * any referenced table/schema is a catalogue object  → catalogue;
          * otherwise any referenced table is a model relation → forward
            (a token like ``pg_class`` inside a string literal lives in a
            Literal node, not a Table, so it cannot hijack the query);
          * no table references at all (a FROM-less metadata probe such as
            ``SELECT version()``) while the regex matched → catalogue.

        When sqlglot cannot parse the SQL we fall back to the regex result
        (True) — the conservative, pre-existing path.
        """
        try:
            statements = sqlglot.parse(sql, read="postgres")
        except Exception:
            return True  # cannot parse → keep legacy regex routing
        if not statements or statements[0] is None:
            return True

        saw_table = False
        for statement in statements:
            for table in statement.find_all(exp.Table):
                saw_table = True
                schema = (table.db or "").lower()
                if schema in _CATALOGUE_SCHEMAS:
                    return True
                name = (table.name or "").lower()
                if name in _CATALOGUE_TABLE_NAMES:
                    return True
                if any(name.startswith(p) for p in _CATALOGUE_TABLE_PREFIXES):
                    return True
        # A query that references model tables (and no catalogue object) is a
        # user data query — forward it even if a token appears in a literal.
        if saw_table:
            return False
        # No table references: a FROM-less metadata probe. The regex already
        # confirmed a catalogue token, so route it to the catalogue engine.
        return True

    def relation_for_oid(self, oid: int) -> str | None:
        """The relation registered under ``pg_class`` OID *oid*, if any."""
        index = int(oid) - _TABLE_OID_BASE
        if 0 <= index < len(self._model_names):
            return self._model_names[index]
        return None

    @staticmethod
    def references_catalogue(sql: str) -> bool:
        """Public classifier: True if *sql* must be served by the catalogue.

        Combines the cheap ``_CATALOGUE_RE`` pre-filter with the AST relation
        check (``_references_catalogue``) — the exact gate ``execute`` applies
        below, exposed so callers can decide WITHOUT executing. A parse failure
        stays conservative (``_references_catalogue`` returns True), so
        ambiguous metadata SQL keeps the security-safe catalogue path.

        The result depends only on *sql*, never on catalogue contents, so it is
        safe to call before a catalogue rebuild. The JDBC handlers use it to
        refresh the CLS catalogue ONLY for real catalogue queries, instead of
        reloading the whole tenant's model metadata before every ordinary query
        (the ~8s-per-query hot-path regression from the unconditional refresh).
        """
        if not _CATALOGUE_RE.search(sql):
            return False
        return CatalogueDB._references_catalogue(sql)

    def execute(
        self, sql: str, **budget,
    ) -> tuple[list[tuple[str, int]], list[list[str | None]]] | None:
        """Execute SQL against the catalogue if it references system tables.

        Returns ``(col_desc_with_oids, rows)`` on match, or ``None`` if the
        SQL should be forwarded to the query-router. *budget* bounds the
        statement: ``deadline``, ``cancel``, ``max_rows`` and ``max_bytes``
        (see ``_run``).

        F-001-03: routing is decided by AST inspection of referenced relations
        and functions, not by a substring scan of raw text — so a model query
        whose literal merely contains ``pg_class`` or ``current_setting(`` is
        no longer hijacked to the catalogue engine. The cheap regex remains a
        fast pre-filter (no catalogue tokens at all → forward immediately).
        """
        if not self.references_catalogue(sql):
            # Regex missed, or matched only inside a string literal / model
            # relation; this is a user data query — forward to the router.
            return None

        return self._run(sql, **budget)

    def describe(
        self, sql: str, *, deadline: float | None = None,
        cancel: threading.Event | None = None, **_limits,
    ) -> list[tuple[str, int]] | None:
        """Result columns of a catalogue statement, read without its rows.

        Returns ``None`` for SQL the catalogue does not answer. The statement
        is prepared under ``LIMIT 0``, so SQLite reports its columns without
        producing a row; a statement SQLite cannot wrap so has its columns
        read from its own cursor, whose rows are never fetched. The columns
        are named and typed exactly as ``execute`` names and types them
        (``_result_columns``), within the same budget. Failures raise
        ``CatalogueQueryError`` as ``execute`` does.
        """
        if not self.references_catalogue(sql):
            return None
        with self._statement_budget(deadline, cancel):
            translated = self._translate(sql, exact_numeric=False)
            self._stop_if_due()

            def columns_of(cursor):
                description = cursor.description
                cursor.close()
                return description

            try:
                description = self._sqlite(
                    f"SELECT * FROM ({translated.sql}) LIMIT 0", translated.sql,
                    columns_of,
                )
            except CatalogueQueryError as exc:
                if exc.sqlstate != "42601":
                    raise
                description = self._sqlite(translated.sql, translated.sql, columns_of)
            return self._result_columns(translated, description, sql)

    @staticmethod
    def _result_columns(translated, description, sql: str) -> list[tuple[str, int]]:
        """PostgreSQL names and type OIDs of a result SQLite describes."""
        if description is None:
            return [("result", _OID_TEXT)]
        columns = list(translated.columns)
        if len(columns) != len(description):
            # The shape resolver and SQLite disagree (a construct the
            # resolver does not model): keep SQLite's names, typed as text,
            # and log it.
            logger.warning(
                "Catalogue result shape unresolved (%d vs %d columns): %s",
                len(columns), len(description), sql[:_LOG_SQL_LIMIT],
            )
            columns = [
                _catalogue_sql.OutputColumn(desc[0], _OID_TEXT) for desc in description
            ]
        return [(column.name, column.oid) for column in columns]

    def _translate(self, sql: str, *, exact_numeric: bool):
        try:
            return _catalogue_sql.translate(
                sql, tuple(sorted(self._project_schema_oid)), exact_numeric=exact_numeric,
            )
        except _catalogue_sql.CatalogueTranslationError as exc:
            logger.warning(
                "Catalogue SQL not translatable (%s): %s", exc, sql[:_LOG_SQL_LIMIT],
            )
            raise CatalogueQueryError(str(exc), exc.sqlstate) from exc

    def _sqlite(self, statement: str, logged: str, step=None):
        """Run *statement* on the read-only handle; ``step(cursor)`` reads it.

        A SQLite failure becomes ``CatalogueQueryError``: 57014 when the
        statement was stopped, the function's SQLSTATE when a function
        failed, 54000 for a value over the length limit, else 42601.
        """
        self._function_error = None
        self._function_sqlstate = None
        try:
            cursor = self._conn.execute(statement)
            return cursor if step is None else step(cursor)
        except (sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
            stopped = self._stop_reason()
            message, sqlstate = _sqlite_error(exc)
            if stopped:
                message, sqlstate = stopped, "57014"
            elif self._function_error:
                message, sqlstate = self._function_error, self._function_sqlstate or "42601"
            logger.warning(
                "Catalogue SQL failed (%s): %s", message, logged[:_LOG_SQL_LIMIT],
            )
            raise CatalogueQueryError(message, sqlstate) from exc

    def _run(
        self, sql: str, *, exact_numeric: bool = False,
        deadline: float | None = None, max_rows: int = 0, max_bytes: int = 0,
        cancel: threading.Event | None = None,
    ) -> tuple[list[tuple[str, int]], list[list[str | None]]]:
        """Translate and run *sql*; PostgreSQL names, type OIDs and text values.

        Raises ``CatalogueQueryError`` naming the construct or the failure
        (Bug-10539: never a fabricated empty result). The statement stops with
        SQLSTATE 57014 once *deadline* (``time.monotonic``) passes or *cancel*
        is set, from translation to the last converted value, and with 54000
        as soon as its result passes *max_rows* rows or *max_bytes* bytes
        (0: no limit), measured as ``result_row_bytes``. Rows are read and
        converted one at a time, so a refused result is never held whole.
        """
        with self._statement_budget(deadline, cancel):
            translated = self._translate(sql, exact_numeric=exact_numeric)
            self._stop_if_due()

            def read(cursor):
                columns = self._result_columns(translated, cursor.description, sql)
                if cursor.description is None:
                    return columns, []
                converters = [
                    _constant_numeric.numeric_value if exact_numeric and oid == _OID_NUMERIC
                    else self._convert_output(oid)
                    for _name, oid in columns
                ]
                rows: list[list[str | None]] = []
                size = 0
                # One row at a time: a row past the row cap is the only one
                # read ahead, and each row is measured as soon as it is read.
                for fetched in cursor:
                    if max_rows > 0 and len(rows) >= max_rows:
                        raise CatalogueQueryError(
                            f"Catalogue result exceeds the configured JDBC portal "
                            f"row buffer cap ({max_rows:,} rows). Narrow the query "
                            f"(add filters or a LIMIT clause) to reduce the result size.",
                            "54000",
                        )
                    try:
                        row = [convert(value) for convert, value in zip(converters, fetched)]
                    except NumericError as exc:
                        raise CatalogueQueryError(str(exc), numeric_error_sqlstate(str(exc))) from exc
                    except InvalidOperation as exc:
                        raise CatalogueQueryError("invalid input syntax for type numeric", "22P02") from exc
                    del fetched
                    size += result_row_bytes(row)
                    if max_bytes > 0 and size > max_bytes:
                        raise CatalogueQueryError(
                            f"Catalogue result exceeds the configured query byte "
                            f"ceiling ({max_bytes:,} bytes). Narrow the query (add "
                            f"filters or a LIMIT clause) to reduce the result size.",
                            "54000",
                        )
                    rows.append(row)
                    self._stop_if_due()
                return columns, rows

            return self._sqlite(translated.sql, translated.sql, read)

    def evaluate_constant_select(
        self, sql: str, **budget,
    ) -> tuple[list[tuple[str, int]], list[list[str | None]]] | None:
        """Evaluate a FROM-less scalar SELECT through the read-only engine.

        F-001-05: used for expressions the gateway will not echo as text
        (``SELECT 1+1``, ``SELECT now()``). Runs against the read-only
        connection (authorizer + ``query_only`` still apply). Returns
        ``(col_desc, rows)`` on success, or ``None`` when SQLite cannot
        evaluate it (caller then returns a clear unsupported error). A refusal
        with its own SQLSTATE, such as 42P01 for a model table, is raised.
        """
        try:
            return self._run(sql, exact_numeric=True, **budget)
        except CatalogueQueryError as exc:
            if isinstance(exc.__cause__, _catalogue_sql.CatalogueSyntaxError):
                raise
            if exc.sqlstate != "42601":
                raise
            logger.debug("Constant SELECT not evaluable by catalogue: %s (%s)", sql[:200], exc)
            return None

    def close(self) -> None:
        self.interrupt()
        try:
            self._conn.close()
        except Exception:
            pass
        try:
            self._conn_rw.close()
        except Exception:
            pass


# -----------------------------------------------------------------------
# DDL: every catalogue relation comes from the generated PostgreSQL layout
# (Bug-10539); only Tessallite's own relations are written by hand.
# -----------------------------------------------------------------------
_TESSALLITE_DDL: list[str] = [
    # -- info.* virtual tables (Tessallite trust signals) --
    """CREATE TABLE info_model_freshness (
        model_name TEXT, measure_name TEXT,
        last_refreshed_at TEXT, source_system TEXT
    )""",
    """CREATE TABLE info_model_lineage (
        model_name TEXT, object_type TEXT, object_name TEXT,
        source_table TEXT, source_column TEXT
    )""",
    """CREATE TABLE info_model_owners (
        model_name TEXT, owner_user_email TEXT, owner_team TEXT
    )""",
    # -- pg_get_keywords() is a set-returning function in PostgreSQL; its
    # result is held as a table (pgJDBC calls SELECT * FROM pg_get_keywords()).
    """CREATE TABLE pg_get_keywords (
        word TEXT, catcode TEXT, barelabel INTEGER, catdesc TEXT, baredesc TEXT
    )""",
]

# Columns kept beyond PostgreSQL 15's layout, each for a named consumer.
_COMPAT_EXTRA_COLUMNS: dict[str, list[tuple[str, str]]] = {
    # pg_proc.proisagg was removed in PostgreSQL 11 (prokind = 'a' replaced
    # it); the Looker catalogue contract still reads it
    # (tests/test_looker_catalog_contract.py).
    "pg_proc": [("proisagg", "INTEGER DEFAULT 0")],
}

_BOOL_TYPE_OID = 16
_INTEGER_TYPE_OIDS = frozenset({
    20, 21, 23, 26, 28, 29, 5069,          # int8 int2 int4 oid xid cid xid8
    24, 2202, 2203, 2204, 2205, 2206,      # regproc regprocedure regoper regoperator regclass regtype
    3734, 3769, 4089, 4096, 4191,          # regconfig regdictionary regnamespace regrole regcollation
})
_REAL_TYPE_OIDS = frozenset({700, 701})


def _sqlite_table_name(schema: str, name: str) -> str:
    """SQLite table holding PostgreSQL relation *schema*.*name*."""
    return name if schema == "pg_catalog" else f"{schema}_{name}"


def _sqlite_column_ddl(column) -> str:
    """One column: SQLite affinity from the PostgreSQL type; NOT NULL columns
    get PostgreSQL's zero value as default, nullable ones default to NULL."""
    quoted = '"' + column.name.replace('"', '""') + '"'
    if column.oid == _BOOL_TYPE_OID:
        # booleans are 0 / 1 (shared.sqlglot_pg_catalogue representation)
        return f"{quoted} INTEGER" + (" DEFAULT 0" if column.notnull else "")
    if column.oid in _INTEGER_TYPE_OIDS:
        return f"{quoted} INTEGER" + (" DEFAULT 0" if column.notnull else "")
    if column.oid in _REAL_TYPE_OIDS:
        return f"{quoted} REAL" + (" DEFAULT 0" if column.notnull else "")
    return f"{quoted} TEXT" + (" DEFAULT ''" if column.notnull else "")


def _layout_ddl() -> list[str]:
    statements = []
    for relation in _layout.load_layout().relations.values():
        table = _sqlite_table_name(relation.schema, relation.name)
        columns = [_sqlite_column_ddl(column) for column in relation.columns]
        columns += [f'"{name}" {ddl}' for name, ddl in _COMPAT_EXTRA_COLUMNS.get(table, [])]
        statements.append(f"CREATE TABLE {table} ({', '.join(columns)})")
    return statements


@lru_cache(maxsize=None)
def _bool_columns(table: str) -> frozenset[str]:
    """Boolean columns of a catalogue table (stored as 0 / 1)."""
    names = set()
    for relation in _layout.load_layout().relations.values():
        if _sqlite_table_name(relation.schema, relation.name) == table:
            names = {c.name for c in relation.columns if c.oid == _BOOL_TYPE_OID}
    names |= {n for n, oid in _catalogue_sql.COMPAT_EXTRA_COLUMNS.get(table, ()) if oid == _BOOL_TYPE_OID}
    return frozenset(names)


def _bool_value(value):
    if value is None or isinstance(value, int):
        return value
    return 1 if str(value).strip().lower() in ("t", "true", "on", "yes", "1") else 0


def _insert_rows(c: sqlite3.Connection, table: str, rows: list[dict]) -> None:
    """Insert *rows* (column -> value); unnamed columns take their default.

    Boolean columns accept PostgreSQL's text spellings ('t' / 'f') and are
    stored as 0 / 1.
    """
    if not rows:
        return
    columns = list(rows[0])
    booleans = _bool_columns(table)
    bool_positions = [i for i, name in enumerate(columns) if name in booleans]
    getter = operator.itemgetter(*columns)
    if len(columns) == 1:
        values = [(getter(row),) for row in rows]
    else:
        values = [getter(row) for row in rows]
    if bool_positions:
        converted = []
        for value in values:
            value = list(value)
            for i in bool_positions:
                value[i] = _bool_value(value[i])
            converted.append(value)
        values = converted
    names = ", ".join('"' + name + '"' for name in columns)
    marks = ", ".join("?" for _ in columns)
    c.executemany(f"INSERT INTO {table} ({names}) VALUES ({marks})", values)


class _BatchedInserts:
    """Collects single-row INSERTs per statement and runs them with executemany."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._pending: dict[str, list] = {}

    def execute(self, sql: str, params=()) -> None:
        self._pending.setdefault(sql, []).append(params)

    def executemany(self, sql: str, rows) -> None:
        self._conn.executemany(sql, rows)

    def flush(self) -> None:
        for sql, rows in self._pending.items():
            self._conn.executemany(sql, rows)
        self._pending.clear()


def _rows_from(columns, rows) -> list[dict]:
    return [dict(zip(columns, row)) for row in rows]


_TEMPLATE_LOCK = threading.Lock()


@lru_cache(maxsize=2)
def _template_database(version_key: str) -> sqlite3.Connection:
    """The per-process catalogue template: every relation, plus the rows that
    do not depend on the connection (settings, built-in types, access methods,
    keywords, the system namespaces and role). Each connection's catalogue
    starts as a page copy of it (``sqlite3.Connection.backup``), which keeps
    the full layout off the per-connection setup cost (spec R2).
    """
    del version_key  # cache key only: the settings overlay reads the version
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    for ddl in _layout_ddl() + _TESSALLITE_DDL:
        conn.execute(ddl)
    layout = _layout.load_layout()
    setting_columns, setting_rows = _layout.settings_rows()
    _insert_rows(conn, "pg_settings", _rows_from(setting_columns, setting_rows))
    _insert_rows(conn, "pg_type", _rows_from(layout.type_columns, layout.type_rows))
    _insert_rows(conn, "pg_am", _rows_from(layout.access_method_columns, layout.access_method_rows))
    _insert_rows(conn, "pg_range", _rows_from(layout.range_columns, layout.range_rows))
    # pg_proc: the aggregate functions the gateway serves, and the receive
    # functions the built-in types name (Npgsql joins pg_type.typreceive to
    # pg_proc, Bug-5552/5553). Nothing else.
    aggregates = [
        ("sum", _OID_NUMERIC, _OID_NUMERIC),
        ("avg", _OID_NUMERIC, _OID_NUMERIC),
        ("min", _OID_NUMERIC, _OID_NUMERIC),
        ("max", _OID_NUMERIC, _OID_NUMERIC),
        ("count", _OID_INT8, _OID_TEXT),
        ("count_distinct", _OID_INT8, _OID_TEXT),
    ]
    _insert_rows(conn, "pg_proc", [
        {"oid": 210000 + ordinal, "proname": name, "pronamespace": PUBLIC_SCHEMA_OID,
         "proowner": 10, "prolang": 12, "pronargs": 1, "prorettype": ret,
         "prokind": "a", "proisagg": "t", "proargtypes": str(arg)}
        for ordinal, (name, ret, arg) in enumerate(aggregates, start=1)
    ])
    receive_procs = [
        dict(zip(layout.proc_columns, row)) for row in layout.proc_rows
        if str(row[1]).endswith("recv")
    ]
    _insert_rows(conn, "pg_proc", [
        {"oid": p["oid"], "proname": p["proname"], "pronamespace": p["pronamespace"],
         "proowner": 10, "prolang": 12, "pronargs": p["pronargs"],
         "prorettype": p["prorettype"], "prokind": p["prokind"],
         "proargtypes": p["proargtypes"], "proisagg": "f"}
        for p in receive_procs
    ])
    _insert_rows(conn, "pg_namespace", [
        {"oid": 11, "nspname": "pg_catalog", "nspowner": 10},
        {"oid": PUBLIC_SCHEMA_OID, "nspname": "public", "nspowner": 10},
        {"oid": _INFO_SCHEMA_OID, "nspname": "info", "nspowner": 10},
        {"oid": _INFORMATION_SCHEMA_OID, "nspname": "information_schema", "nspowner": 10},
    ])
    _insert_rows(conn, "pg_description", [
        {"objoid": oid, "classoid": _PG_NAMESPACE_CLASS_OID, "objsubid": 0, "description": text}
        for oid, text in _STATIC_NAMESPACE_DESCRIPTIONS
    ])
    _insert_rows(conn, "pg_roles", [{
        "rolname": "tessallite", "rolsuper": "f", "rolinherit": "t",
        "rolcreaterole": "f", "rolcreatedb": "f", "rolcanlogin": "t",
        "rolreplication": "f", "rolconnlimit": -1, "rolpassword": "********",
        "rolbypassrls": "f", "oid": 10,
    }])
    _insert_rows(conn, "pg_user", [{
        "usename": "tessallite", "usesysid": 10, "usecreatedb": "f", "usesuper": "f",
        "userepl": "f", "usebypassrls": "f", "passwd": "********",
    }])
    _insert_rows(conn, "pg_tablespace", [
        {"oid": 1663, "spcname": "pg_default", "spcowner": 10},
    ])
    conn.executemany(
        "INSERT INTO pg_get_keywords VALUES (?, ?, 1, ?, 'can be bare label')",
        _PG_KEYWORDS,
    )
    conn.commit()
    return conn


def _copy_template(target: sqlite3.Connection) -> None:
    template = _template_database(_layout.reported_server_version())
    with _TEMPLATE_LOCK:
        template.backup(target)


# SQL reserved words for pg_get_keywords (subset matching PG 15 output)
_PG_KEYWORDS: list[tuple[str, str, str]] = [
    ("select", "R", "reserved"),
    ("from", "R", "reserved"),
    ("where", "R", "reserved"),
    ("and", "R", "reserved"),
    ("or", "R", "reserved"),
    ("not", "R", "reserved"),
    ("in", "R", "reserved"),
    ("is", "R", "reserved"),
    ("null", "R", "reserved"),
    ("true", "R", "reserved"),
    ("false", "R", "reserved"),
    ("as", "R", "reserved"),
    ("on", "R", "reserved"),
    ("join", "R", "reserved"),
    ("left", "R", "reserved"),
    ("right", "R", "reserved"),
    ("inner", "R", "reserved"),
    ("outer", "R", "reserved"),
    ("cross", "R", "reserved"),
    ("full", "R", "reserved"),
    ("group", "R", "reserved"),
    ("order", "R", "reserved"),
    ("by", "R", "reserved"),
    ("having", "R", "reserved"),
    ("limit", "R", "reserved"),
    ("offset", "R", "reserved"),
    ("union", "R", "reserved"),
    ("all", "R", "reserved"),
    ("distinct", "R", "reserved"),
    ("case", "R", "reserved"),
    ("when", "R", "reserved"),
    ("then", "R", "reserved"),
    ("else", "R", "reserved"),
    ("end", "R", "reserved"),
    ("exists", "R", "reserved"),
    ("between", "R", "reserved"),
    ("like", "R", "reserved"),
    ("insert", "R", "reserved"),
    ("update", "R", "reserved"),
    ("delete", "R", "reserved"),
    ("create", "R", "reserved"),
    ("drop", "R", "reserved"),
    ("alter", "R", "reserved"),
    ("table", "R", "reserved"),
    ("index", "R", "reserved"),
    ("into", "R", "reserved"),
    ("values", "R", "reserved"),
    ("set", "R", "reserved"),
    ("begin", "R", "reserved"),
    ("commit", "R", "reserved"),
    ("rollback", "R", "reserved"),
    ("grant", "R", "reserved"),
    ("revoke", "R", "reserved"),
    ("primary", "R", "reserved"),
    ("foreign", "R", "reserved"),
    ("key", "R", "reserved"),
    ("references", "R", "reserved"),
    ("constraint", "R", "reserved"),
    ("default", "R", "reserved"),
    ("check", "R", "reserved"),
    ("unique", "R", "reserved"),
    ("asc", "R", "reserved"),
    ("desc", "R", "reserved"),
    ("with", "R", "reserved"),
    ("recursive", "R", "reserved"),
    ("cast", "R", "reserved"),
    ("current_date", "R", "reserved"),
    ("current_time", "R", "reserved"),
    ("current_timestamp", "R", "reserved"),
]
