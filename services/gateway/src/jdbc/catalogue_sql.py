"""Catalogue statement translation and result shape (Bug-10539).

A BI tool's PostgreSQL metadata statement is answered by the SQLite catalogue
imitation (``catalogue.CatalogueDB``). This module:

1. parses the statement with sqlglot (postgres);
2. resolves every expression's PostgreSQL type against the generated layout
   (``pg_catalogue_layout``), and each result column's PostgreSQL name and
   type OID (what a real PostgreSQL 15 puts in its RowDescription);
3. maps catalogue relations to their SQLite tables and applies the gateway's
   public-schema compatibility (Bug-5552/5553);
4. hands the tree to the shared sqlglot extension
   (``shared.sqlglot_pg_catalogue`` via ``shared.sqlglot_compat``) for the
   PostgreSQL -> SQLite translation.

A statement that cannot be translated raises :class:`CatalogueTranslationError`
naming the construct; nothing is answered with a fabricated empty result.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, datetime, time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from uuid import UUID

import sqlglot
from sqlglot import exp

from shared.sqlglot_compat import (
    PgCataloguePostgres,
    SQLITE_NUMERIC_COLLATION,
    UntranslatableConstruct,
    pg_cast_target_name,
    translate_pg_catalogue_to_sqlite,
)
from src.jdbc import pg_catalogue_layout as _layout

BOOL, INT2, INT4, INT8, TEXT, OID, NAME, CHAR = 16, 21, 23, 20, 25, 26, 19, 18
FLOAT4, FLOAT8, NUMERIC, UNKNOWN, RECORD = 700, 701, 1700, 705, 2249
VARCHAR = 1043
TIMESTAMPTZ, TIMETZ, DATE, TEXT_ARRAY, NAME_ARRAY = 1184, 1266, 1082, 1009, 1003
REGCLASS, REGTYPE, REGPROC, REGNAMESPACE, REGROLE = 2205, 2206, 24, 4089, 4096
INT2VECTOR, OIDVECTOR = 22, 30
_EXPANDARRAY = "_pg_expandarray"


def numeric_literal_oid(text: str) -> int:
    """PostgreSQL's int4/int8/numeric choice for an exact numeric literal."""
    if re.fullmatch(r"-?\d+", text):
        digits = text.lstrip("-").lstrip("0")
        if len(digits) > 19:
            return NUMERIC
        value = int(digits or "0")
        if text.startswith("-"):
            value = -value
        return INT4 if -2**31 <= value < 2**31 else INT8 if -2**63 <= value < 2**63 else NUMERIC
    return NUMERIC


class CatalogueTranslationError(Exception):
    """A catalogue statement the translator cannot handle (names the construct)."""

    sqlstate = "42601"


class CatalogueSyntaxError(CatalogueTranslationError):
    """Invalid SQL that must reach the client as a syntax error."""


class CatalogueTypeError(CatalogueTranslationError):
    """Incompatible PostgreSQL result types (datatype_mismatch)."""

    sqlstate = "42804"


class CatalogueUndefinedRelation(CatalogueTranslationError):
    """A system catalogue relation does not exist."""

    sqlstate = "42P01"


class CatalogueValueError(CatalogueTranslationError):
    """A set-output unknown literal cannot be converted to its common type."""

    def __init__(self, message: str, sqlstate: str = "22P02") -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


@dataclass(frozen=True)
class OutputColumn:
    name: str
    oid: int
    composite: str | None = None


@dataclass(frozen=True)
class TranslatedStatement:
    sql: str
    columns: tuple[OutputColumn, ...]


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _types() -> tuple[dict[str, int], dict[int, int], dict[int, int], dict[int, str]]:
    """(name -> oid, oid -> array oid, array oid -> element oid, oid -> name)."""
    layout = _layout.load_layout()
    index = {name: i for i, name in enumerate(layout.type_columns)}
    by_name: dict[str, int] = {}
    array_of: dict[int, int] = {}
    element_of: dict[int, int] = {}
    name_of: dict[int, str] = {}
    for row in layout.type_rows:
        oid = int(row[index["oid"]])
        name = row[index["typname"]]
        by_name.setdefault(name, oid)
        name_of[oid] = name
        typarray = int(row[index["typarray"]] or 0)
        if typarray:
            array_of[oid] = typarray
        typelem = int(row[index["typelem"]] or 0)
        if typelem and row[index["typcategory"]] == "A":
            element_of[oid] = typelem
    element_of.setdefault(INT2VECTOR, INT2)
    element_of.setdefault(OIDVECTOR, OID)
    for alias, target in {
        "int": "int4", "integer": "int4", "smallint": "int2", "bigint": "int8",
        "boolean": "bool", "real": "float4", "double precision": "float8",
        "float": "float8", "decimal": "numeric", "character varying": "varchar",
        "character": "bpchar", "timestamp with time zone": "timestamptz",
        "timestamp without time zone": "timestamp",
    }.items():
        by_name[alias] = by_name[target]
    return by_name, array_of, element_of, name_of


def type_oid_by_name(name: str) -> int | None:
    by_name, array_of, _element_of, _name_of = _types()
    name = name.lower().replace('"', "")
    for prefix in ("pg_catalog.", "information_schema."):
        if name.startswith(prefix):
            name = name[len(prefix):]
    if name.endswith("[]"):
        base = type_oid_by_name(name[:-2])
        return array_of.get(base) if base is not None else None
    if name in by_name:
        return by_name[name]
    # information_schema domains go on the wire as their base type
    return {
        "sql_identifier": NAME, "character_data": 1043, "cardinal_number": INT4,
        "yes_or_no": 1043, "time_stamp": TIMESTAMPTZ,
    }.get(name)


def array_oid(oid: int) -> int:
    return _types()[1].get(oid, TEXT_ARRAY)


def array_element_oid(oid: int) -> int | None:
    return _types()[2].get(oid)


def _element_type(oid: int) -> int:
    return array_element_oid(oid) or TEXT


def _type_name(oid: int) -> str:
    return _types()[3].get(oid, "text")


# ---------------------------------------------------------------------------
# Relation shapes
# ---------------------------------------------------------------------------

# Tessallite's own ``info`` schema (trust signals): every column is text.
_INFO_RELATIONS: dict[str, tuple[str, ...]] = {
    "model_freshness": ("model_name", "measure_name", "last_refreshed_at", "source_system"),
    "model_lineage": ("model_name", "object_type", "object_name", "source_table", "source_column"),
    "model_owners": ("model_name", "owner_user_email", "owner_team"),
}
# PostgreSQL 15 pg_get_keywords() result columns.
PG_GET_KEYWORDS_COLUMNS = (
    ("word", TEXT), ("catcode", CHAR), ("barelabel", BOOL), ("catdesc", TEXT), ("baredesc", TEXT),
)
# Columns the imitation keeps beyond PostgreSQL 15 (see catalogue._COMPAT_EXTRA_COLUMNS).
COMPAT_EXTRA_COLUMNS: dict[str, tuple[tuple[str, int], ...]] = {
    "pg_proc": (("proisagg", BOOL),),
}


def sqlite_table_name(schema: str, name: str) -> str:
    """SQLite table holding PostgreSQL relation *schema*.*name*."""
    return name if schema == "pg_catalog" else f"{schema}_{name}"


def catalogue_relation(schema: str | None, name: str) -> tuple[str, list[OutputColumn]] | None:
    """``(sqlite table, columns)`` of a catalogue relation, or None."""
    name = name.lower()
    schema = (schema or "").lower() or None
    if schema == "info":
        columns = _INFO_RELATIONS.get(name)
        if columns is None:
            return None
        return f"info_{name}", [OutputColumn(c, TEXT) for c in columns]
    if schema in (None, "pg_catalog"):
        if name == "pg_get_keywords":
            return None
        relation = _layout.load_layout().relation("pg_catalog", name)
        if relation is None:
            return None
        columns = [OutputColumn(c.name, c.oid) for c in relation.columns]
        columns += [OutputColumn(c, oid) for c, oid in COMPAT_EXTRA_COLUMNS.get(name, ())]
        return name, columns
    if schema == "information_schema":
        relation = _layout.load_layout().relation("information_schema", name)
        if relation is None:
            return None
        return sqlite_table_name("information_schema", name), [
            OutputColumn(c.name, c.oid) for c in relation.columns
        ]
    return None


def catalogue_relation_oid(schema: str | None, name: str) -> int | None:
    """PostgreSQL's OID of a catalogue relation (``tableoid`` of its rows)."""
    schema = (schema or "pg_catalog").lower()
    relation = _layout.load_layout().relation(schema, name.lower())
    return relation.oid if relation is not None else None


# ---------------------------------------------------------------------------
# Scope resolution
# ---------------------------------------------------------------------------

class _Scope:
    def __init__(self, parent: "_Scope | None" = None):
        self.parent = parent
        self.sources: list[tuple[str, list[OutputColumn]]] = []
        self.outputs: list[OutputColumn] = []
        self.relation_oids: dict[str, int] = {}

    def add(self, alias: str, columns: list[OutputColumn], relation_oid: int | None = None) -> None:
        self.sources.append((alias.lower(), columns))
        if relation_oid is not None:
            self.relation_oids[alias.lower()] = relation_oid

    def relation_oid(self, table: str | None) -> int | None:
        """The catalogue relation behind *table* (its ``tableoid``)."""
        if table:
            return self.relation_oids.get(table.lower())
        return next(iter(self.relation_oids.values()), None) if len(self.relation_oids) == 1 else None

    def star(self, alias: str | None = None) -> list[OutputColumn]:
        out: list[OutputColumn] = []
        for source_alias, columns in self.sources:
            if alias is None or source_alias == alias.lower():
                out.extend(columns)
        return out

    def lookup(self, name: str, table: str | None) -> OutputColumn | None:
        scope: _Scope | None = self
        while scope is not None:
            for source_alias, columns in scope.sources:
                if table and source_alias != table.lower():
                    continue
                for column in columns:
                    if column.name == name or column.name.lower() == name.lower():
                        return column
            scope = scope.parent
        return None


def _identifier_name(identifier: exp.Expression | None) -> str:
    if identifier is None:
        return ""
    if isinstance(identifier, exp.Identifier):
        return identifier.name if identifier.quoted else identifier.name.lower()
    return identifier.name.lower()


_FUNCTION_TYPES: dict[str, int] = {
    # catalogue helpers
    "format_type": TEXT, "pg_get_expr": TEXT, "pg_get_constraintdef": TEXT,
    "pg_get_indexdef": TEXT, "pg_get_viewdef": TEXT, "pg_get_triggerdef": TEXT,
    "pg_get_ruledef": TEXT, "pg_get_functiondef": TEXT, "pg_get_function_result": TEXT,
    "pg_get_function_arguments": TEXT, "pg_get_function_identity_arguments": TEXT,
    "pg_get_partkeydef": TEXT, "pg_get_statisticsobjdef": TEXT,
    "pg_get_serial_sequence": TEXT, "pg_get_userbyid": NAME,
    "pg_partition_ancestors": REGCLASS,
    "obj_description": TEXT, "col_description": TEXT, "shobj_description": TEXT,
    "pg_encoding_to_char": NAME, "current_setting": TEXT, "array_to_string": TEXT,
    "array_upper": INT4, "array_lower": INT4, "array_length": INT4, "cardinality": INT4,
    "quote_ident": TEXT, "quote_literal": TEXT, "version": TEXT,
    "current_database": NAME, "current_schema": NAME, "current_user": NAME,
    "session_user": NAME, "current_catalog": NAME, "current_schemas": NAME_ARRAY,
    "pg_tablespace_location": TEXT, "pg_size_pretty": TEXT,
    "pg_total_relation_size": INT8, "pg_relation_size": INT8, "pg_table_size": INT8,
    "pg_indexes_size": INT8, "pg_database_size": INT8, "pg_stat_get_numscans": INT8, "pg_backend_pid": INT4,
    "pg_postmaster_start_time": TIMESTAMPTZ, "pg_is_in_recovery": BOOL,
    "to_regclass": REGCLASS, "to_regtype": REGTYPE, "to_regproc": REGPROC,
    "to_regnamespace": REGNAMESPACE, "txid_current": INT8, "pg_char_to_encoding": INT4,
    "pg_function_is_visible": BOOL, "pg_table_is_visible": BOOL, "pg_type_is_visible": BOOL,
    "pg_opclass_is_visible": BOOL, "pg_operator_is_visible": BOOL,
    "pg_collation_is_visible": BOOL, "pg_conversion_is_visible": BOOL,
    "pg_ts_config_is_visible": BOOL, "pg_statistics_obj_is_visible": BOOL,
    "has_table_privilege": BOOL, "has_schema_privilege": BOOL,
    "has_database_privilege": BOOL, "has_column_privilege": BOOL,
    "has_any_column_privilege": BOOL, "has_function_privilege": BOOL,
    "has_sequence_privilege": BOOL, "has_tablespace_privilege": BOOL,
    "has_type_privilege": BOOL, "has_foreign_data_wrapper_privilege": BOOL,
    "has_server_privilege": BOOL, "has_language_privilege": BOOL,
    "pg_has_role": BOOL, "row_to_json": 114, "inet_server_addr": 869,
    "inet_server_port": INT4, "pg_client_encoding": NAME, "pg_typeof": REGTYPE,
    "generate_series": INT4, "generate_subscripts": INT4, "json_build_object": 114,
    "bool_and": BOOL, "bool_or": BOOL, "format": TEXT, "string_agg": TEXT, "concat": TEXT, "concat_ws": TEXT,
    "upper": TEXT, "lower": TEXT, "replace": TEXT, "substring": TEXT, "substr": TEXT,
    "trim": TEXT, "btrim": TEXT, "ltrim": TEXT, "rtrim": TEXT, "left": TEXT,
    "right": TEXT, "split_part": TEXT, "regexp_replace": TEXT, "initcap": TEXT,
    "length": INT4, "char_length": INT4, "octet_length": INT4, "position": INT4,
    "strpos": INT4, "count": INT8, "row_number": INT8, "rank": INT8,
    "dense_rank": INT8, "now": TIMESTAMPTZ, "current_timestamp": TIMESTAMPTZ,
    "current_date": DATE, "current_time": TIMETZ, "age": 1186, "abs": INT4,
}
_SAME_AS_FIRST_ARGUMENT = {"coalesce", "nullif", "greatest", "least", "min", "max", "abs"}
# PostgreSQL output-column names of functions sqlglot parses into typed nodes.
_FUNCTION_NAMES: dict[type, str] = {
    exp.CurrentSchema: "current_schema", exp.CurrentUser: "current_user",
    exp.SessionUser: "session_user", exp.CurrentCatalog: "current_catalog",
    exp.CurrentSchemas: "current_schemas", exp.CurrentVersion: "version",
    exp.CurrentTimestamp: "now", exp.CurrentDate: "current_date",
    exp.CurrentTime: "current_time",
    exp.ArraySize: "array_length", exp.GroupConcat: "string_agg",
    exp.ArrayAgg: "array_agg", exp.Coalesce: "coalesce", exp.Nullif: "nullif",
    exp.Count: "count", exp.Sum: "sum", exp.Avg: "avg", exp.Min: "min",
    exp.Max: "max", exp.Upper: "upper", exp.Lower: "lower", exp.Length: "length",
    exp.StrPosition: "position", exp.Substring: "substring", exp.Trim: "btrim",
    exp.RowNumber: "row_number", exp.Left: "left", exp.Right: "right",
    exp.Greatest: "greatest", exp.Least: "least", exp.Concat: "concat",
    exp.ArrayToString: "array_to_string", exp.Replace: "replace",
    exp.Explode: "unnest", exp.LogicalAnd: "bool_and", exp.LogicalOr: "bool_or",
    exp.Format: "format",
}
_NUMERIC_RANK = {INT2: 1, INT4: 2, INT8: 3, NUMERIC: 4, FLOAT4: 5, FLOAT8: 6}


@lru_cache(maxsize=1)
def _type_traits() -> dict[int, tuple[str, bool]]:
    """oid -> (typcategory, typispreferred) from the PostgreSQL 15 layout."""
    layout = _layout.load_layout()
    index = {name: i for i, name in enumerate(layout.type_columns)}
    return {
        int(row[index["oid"]]): (
            row[index["typcategory"]], row[index["typispreferred"]] in (True, "t", "true"),
        )
        for row in layout.type_rows
    }


def _common_type(types: list[int | None]) -> int:
    """PostgreSQL's common type of CASE, VALUES and set outputs.

    The first known type is the candidate; a later type replaces it when the
    candidate converts to it implicitly and not back. Without pg_cast this
    reads the layout's categories: string types convert both ways (the
    candidate stays); a numeric candidate that is not its category's preferred
    type moves to a preferred one (oid, float8) or a wider numeric type.
    """
    known = [t for t in types if t not in (None, UNKNOWN)]
    if not known:
        return TEXT
    traits = _type_traits()
    candidate = known[0]
    for other in known[1:]:
        category, preferred = traits.get(candidate, ("", False))
        other_category = traits.get(other, ("", False))[0]
        if other_category != category:
            raise CatalogueTypeError(
                f"types {_type_name(candidate)} and {_type_name(other)} cannot be matched"
            )
        if other == candidate or preferred or category != "N":
            continue
        if traits.get(other, ("", False))[1] or (
            _NUMERIC_RANK.get(other, 0) > _NUMERIC_RANK.get(candidate, 99)
        ):
            candidate = other
    return candidate


def _check_unknown_set_literal(projection: exp.Expression, oid: int) -> None:
    """Validate an unknown string against the one common type chosen above."""
    while isinstance(projection, (exp.Alias, exp.Paren)):
        projection = projection.this
    if not isinstance(projection, exp.Literal) or not projection.is_string:
        return
    if projection.meta.get("pg_type") != UNKNOWN:
        return
    value = projection.this.strip()
    if oid in (INT2, INT4, INT8, OID):
        valid = re.fullmatch(r"[+-]?[0-9]+", value) is not None
    elif oid in (NUMERIC, FLOAT4, FLOAT8):
        try:
            Decimal(value)
            valid = True
        except InvalidOperation:
            valid = False
    elif oid == BOOL:
        valid = value.lower() in (
            "true", "false", "t", "f", "yes", "no", "y", "n", "on", "off", "1", "0",
        )
    elif oid in (DATE, 1083, TIMETZ, 1114, TIMESTAMPTZ):
        valid = value.lower() in ("now", "today", "tomorrow", "yesterday", "epoch", "infinity", "-infinity")
        if not valid:
            try:
                if oid == DATE:
                    date.fromisoformat(value)
                elif oid in (1083, TIMETZ):
                    time.fromisoformat(value)
                else:
                    datetime.fromisoformat(value)
                valid = True
            except ValueError:
                pass
    elif oid == 2950:
        try:
            UUID(value)
            valid = True
        except ValueError:
            valid = False
    else:
        return
    if not valid:
        type_name = {INT2: "smallint", INT4: "integer", INT8: "bigint", BOOL: "boolean"}.get(
            oid, _type_name(oid)
        )
        sqlstate = (
            "22008" if re.search(r"\d", value) else "22007"
        ) if oid in (DATE, 1083, TIMETZ, 1114, TIMESTAMPTZ) else "22P02"
        raise CatalogueValueError(
            f'invalid input syntax for type {type_name}: "{projection.this}"', sqlstate,
        )


def _function_name(node: exp.Expression) -> str | None:
    if isinstance(node, exp.Anonymous):
        return node.name.lower()
    for cls in type(node).__mro__:
        if cls in _FUNCTION_NAMES:
            return _FUNCTION_NAMES[cls]
    if isinstance(node, exp.Func):
        return node.sql_name().lower()
    return None


class _Resolver:
    """Annotates ``meta["pg_type"]`` on every expression and computes shapes."""

    def __init__(self) -> None:
        self.ctes: list[dict[str, list[OutputColumn]]] = [{}]

    # -- queries ----------------------------------------------------------
    def query(
        self, node: exp.Expression, parent: _Scope | None, *, preserve_unknown: bool = False,
    ) -> list[OutputColumn]:
        if isinstance(node, exp.Subquery):
            return self.query(node.this, parent, preserve_unknown=preserve_unknown)
        if isinstance(node, exp.Paren):
            return self.query(node.this, parent, preserve_unknown=preserve_unknown)
        if isinstance(node, (exp.Union, exp.Intersect, exp.Except)):
            self._with(node, parent)
            left = self.query(node.left, parent, preserve_unknown=True)
            right = self.query(node.right, parent, preserve_unknown=True)
            self.ctes.pop()
            if len(left) != len(right):
                operation = type(node).__name__.upper()
                raise CatalogueSyntaxError(
                    f"each {operation} query must have the same number of columns"
                )
            columns = [
                OutputColumn(column.name, _common_type([column.oid, right[i].oid]))
                for i, column in enumerate(left)
            ]
            for branch in (node.left, node.right):
                if isinstance(branch, exp.Select):
                    for projection, column in zip(branch.expressions, columns):
                        _check_unknown_set_literal(projection, column.oid)
                elif isinstance(branch, exp.Values):
                    for row in branch.expressions:
                        for projection, column in zip(row.expressions, columns):
                            _check_unknown_set_literal(projection, column.oid)
            node.meta["pg_output_types"] = tuple(column.oid for column in columns)
            return columns
        if isinstance(node, exp.Select):
            return self._select(node, parent, preserve_unknown=preserve_unknown)
        if isinstance(node, exp.Values):
            if not node.expressions:
                return []
            width = len(node.expressions[0].expressions)
            if any(len(row.expressions) != width for row in node.expressions[1:]):
                raise CatalogueSyntaxError("VALUES lists must all be the same length")
            scope = _Scope(parent)
            columns = []
            for i in range(width):
                cell_types = [self.annotate(row.expressions[i], scope) for row in node.expressions]
                oid = (
                    UNKNOWN if preserve_unknown and all(t == UNKNOWN for t in cell_types)
                    else _common_type(cell_types)
                )
                columns.append(OutputColumn(f"column{i + 1}", oid))
            for row in node.expressions:
                for projection, column in zip(row.expressions, columns):
                    _check_unknown_set_literal(projection, column.oid)
            node.meta["pg_output_types"] = tuple(column.oid for column in columns)
            return columns
        raise CatalogueTranslationError(f"unsupported statement: {type(node).__name__}")

    def _with(self, node: exp.Expression, parent: _Scope | None) -> None:
        frame = dict(self.ctes[-1])
        self.ctes.append(frame)
        with_ = node.args.get("with_") or node.args.get("with")
        if with_ is None:
            return
        for cte in with_.expressions:
            columns = self.query(cte.this, parent)
            alias = cte.args.get("alias")
            names = [c.name for c in alias.columns] if alias is not None and alias.columns else []
            if names:
                columns = [
                    OutputColumn(names[i] if i < len(names) else c.name, c.oid, c.composite)
                    for i, c in enumerate(columns)
                ]
            frame[cte.alias_or_name.lower()] = columns

    def _select(
        self, select: exp.Select, parent: _Scope | None, *, preserve_unknown: bool = False,
    ) -> list[OutputColumn]:
        self._with(select, parent)
        scope = _Scope(parent)
        sources = []
        from_ = select.args.get("from_") or select.args.get("from")
        if from_ is not None:
            sources.append(from_.this)
        for join in select.args.get("joins") or []:
            sources.append(join.this)
        for source in sources:
            self._source(source, scope)
        # everything but the projections first (a scalar subquery in the
        # select list may reference the joined sources, never the reverse)
        for key, value in select.args.items():
            if key in ("expressions", "with_", "with", "from_", "from", "joins", "order"):
                continue
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, exp.Expression):
                    self.annotate(child, scope)
        for join in select.args.get("joins") or []:
            for key in ("on",):
                if join.args.get(key) is not None:
                    self.annotate(join.args[key], scope)
        outputs: list[OutputColumn] = []
        for projection in select.expressions:
            if isinstance(projection, exp.Star):
                outputs.extend(scope.star())
                continue
            if isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
                outputs.extend(scope.star(projection.table))
                continue
            oid = self.annotate(projection, scope)
            composite = projection.meta.get("pg_composite")
            outputs.append(OutputColumn(
                _output_name(projection, self), oid if preserve_unknown else _resolved(oid), composite,
            ))
        scope.outputs = outputs
        select.meta["pg_outputs"] = tuple(outputs)
        order = select.args.get("order")
        if order is not None:
            for ordered in order.expressions:
                target = ordered.this
                if isinstance(target, exp.Column) and not target.table:
                    match = next((o for o in outputs if o.name.lower() == target.name.lower()), None)
                    if match is not None:
                        target.meta["pg_type"] = match.oid
                        continue
                self.annotate(target, scope)
        self.ctes.pop()
        return outputs

    def _source(self, source: exp.Expression, scope: _Scope) -> None:
        alias_node = source.args.get("alias")
        alias = alias_node.name if alias_node is not None and alias_node.name else None
        alias_columns = (
            [c.name for c in alias_node.columns]
            if alias_node is not None and alias_node.columns else []
        )
        if (isinstance(source, exp.Table) and isinstance(source.this, exp.Func)) or isinstance(source, exp.Unnest):
            function = source.this if isinstance(source, exp.Table) else source
            for argument in function.args.values():
                for child in argument if isinstance(argument, list) else [argument]:
                    if isinstance(child, exp.Expression):
                        self.annotate(child, scope)
            name = _function_name(function) or ""
            if isinstance(function, (exp.GenerateSeries, exp.ExplodingGenerateSeries)) or name == "generate_series":
                columns = [OutputColumn(alias or "generate_series", INT4)]
            elif isinstance(function, (exp.Unnest, exp.Explode)) or name == "unnest":
                arrays = [function.this] if isinstance(function, exp.Explode) else list(getattr(function, "expressions", []))
                element = _element_type(arrays[0].meta.get("pg_type", TEXT_ARRAY)) if arrays else TEXT
                columns = [OutputColumn(alias or "unnest", element)]
            elif name == "pg_partition_ancestors":
                columns = [OutputColumn("relid", _FUNCTION_TYPES[name])]
            elif name == "pg_get_keywords":
                columns = [OutputColumn(n, oid) for n, oid in PG_GET_KEYWORDS_COLUMNS]
            else:
                raise CatalogueTranslationError(f"unsupported set-returning function {name or function.sql('postgres')}")
            if isinstance(source, exp.Table) and source.args.get("ordinality"):
                columns = columns + [OutputColumn("ordinality", INT8)]
            if alias_columns:
                columns = [
                    OutputColumn(alias_columns[i] if i < len(alias_columns) else c.name, c.oid)
                    for i, c in enumerate(columns)
                ]
            scope.add(alias or name, columns)
            return
        if isinstance(source, exp.Table):
            name = source.name
            schema = source.db or None
            relation_oid = None
            if not schema and name.lower() in self.ctes[-1]:
                columns = self.ctes[-1][name.lower()]
            else:
                relation = catalogue_relation(schema, name)
                if relation is None and schema is None and name.lower() == "pg_get_keywords":
                    columns = [OutputColumn(n, oid) for n, oid in PG_GET_KEYWORDS_COLUMNS]
                elif relation is None:
                    if (schema or "").lower() in ("pg_catalog", "information_schema", "info") or (
                        not schema and name.lower().startswith("pg_")
                    ):
                        raise CatalogueUndefinedRelation(
                            f"relation {source.sql('postgres')} does not exist"
                        )
                    columns = []
                else:
                    columns = relation[1]
                    relation_oid = catalogue_relation_oid(schema, name)
            if alias_columns:
                columns = [
                    OutputColumn(alias_columns[i] if i < len(alias_columns) else c.name, c.oid, c.composite)
                    for i, c in enumerate(columns)
                ]
            scope.add(alias or name, columns, relation_oid)
            return
        if isinstance(source, (exp.Subquery, exp.Values)):
            columns = self.query(source.this if isinstance(source, exp.Subquery) else source, scope.parent)
            if alias_columns:
                columns = [
                    OutputColumn(alias_columns[i] if i < len(alias_columns) else c.name, c.oid, c.composite)
                    for i, c in enumerate(columns)
                ]
            scope.add(alias or "", columns)
            return
        raise CatalogueTranslationError(f"unsupported FROM item {source.sql('postgres')}")

    # -- expressions ------------------------------------------------------
    def annotate(self, node: exp.Expression, scope: _Scope) -> int:
        if "pg_type" in (node.meta or {}):
            return node.meta["pg_type"]
        oid = self._infer(node, scope)
        node.meta["pg_type"] = oid
        if oid in _types()[2]:
            node.meta["pg_is_array"] = True
        return oid

    def _children(self, node: exp.Expression, scope: _Scope) -> list[int]:
        types = []
        for child in node.iter_expressions():
            if isinstance(child, (exp.Select, exp.Union, exp.Subquery)):
                types.append(self._subquery_type(child, scope))
            else:
                types.append(self.annotate(child, scope))
        return types

    def _subquery_type(self, node: exp.Expression, scope: _Scope) -> int:
        columns = self.query(node, scope)
        node.meta["pg_type"] = columns[0].oid if columns else TEXT
        return node.meta["pg_type"]

    def _infer(self, node: exp.Expression, scope: _Scope) -> int:
        if isinstance(node, exp.Column):
            if isinstance(node.this, exp.Star):
                return RECORD
            column = scope.lookup(node.name, node.table or None)
            if column is None and node.name.lower() == "tableoid":
                # system column: the OID of the catalogue table read
                relation_oid = scope.relation_oid(node.table or None)
                if relation_oid is not None:
                    node.meta["pg_literal"] = relation_oid
                    return OID
            if column is None:
                return TEXT
            if column.composite:
                node.meta["pg_composite"] = column.composite
            return column.oid
        if isinstance(node, (exp.Subquery, exp.Select, exp.Union)):
            return self._subquery_type(node, scope)
        child_types = self._children(node, scope)
        if isinstance(node, (exp.Order, exp.Distinct)):
            # an aggregate's argument, array_agg(DISTINCT x ORDER BY y): the type of x
            return child_types[0] if child_types else TEXT
        if isinstance(node, (exp.Alias, exp.Paren, exp.Escape)):
            if node.this.meta.get("pg_composite"):
                node.meta["pg_composite"] = node.this.meta["pg_composite"]
            return child_types[0] if child_types else TEXT
        if isinstance(node, exp.Literal):
            if node.is_string:
                return UNKNOWN
            return numeric_literal_oid(node.this)
        if isinstance(node, exp.Null):
            return UNKNOWN
        if isinstance(node, exp.Boolean):
            return BOOL
        if isinstance(node, exp.Cast):
            target = pg_cast_target_name(node.args["to"])
            oid = type_oid_by_name(target)
            if oid is None:
                raise CatalogueTranslationError(f"type {target} does not exist")
            return oid
        if isinstance(node, (exp.Predicate, exp.And, exp.Or, exp.Not, exp.Exists,
                             exp.RegexpLike, exp.RegexpILike, exp.Operator)):
            return BOOL
        if isinstance(node, exp.DPipe):
            return next((t for t in child_types if t in _types()[2]), TEXT)
        if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)):
            known = [t for t in child_types if t in _NUMERIC_RANK]
            return max(known, key=_NUMERIC_RANK.get) if known else INT4
        if isinstance(node, (exp.BitwiseAnd, exp.BitwiseOr, exp.BitwiseXor, exp.Neg, exp.BitwiseNot)):
            return next((t for t in child_types if t != UNKNOWN), INT4)
        if isinstance(node, exp.Case):
            # PostgreSQL resolves a CASE with its ELSE result first
            # (transformCaseExpr), then the THEN results in order: CASE WHEN ...
            # THEN data_type || 'x' ELSE data_type END is varchar (Bug-12847).
            branches = [node.args.get("default")]
            branches += [i.args.get("true") for i in node.args.get("ifs") or []]
            return _common_type([
                branch.meta.get("pg_type") for branch in branches if branch is not None
            ])
        if isinstance(node, exp.If):
            return child_types[1] if len(child_types) > 1 else TEXT
        if isinstance(node, exp.Array):
            first = next((t for t in child_types if t != UNKNOWN), TEXT)
            return array_oid(first)
        if isinstance(node, exp.Bracket):
            return _element_type(node.this.meta.get("pg_type", TEXT_ARRAY))
        if isinstance(node, exp.Dot):
            if isinstance(node.expression, exp.Func):
                if node.expression.meta.get("pg_composite"):
                    node.meta["pg_composite"] = node.expression.meta["pg_composite"]
                return node.expression.meta.get("pg_type", TEXT)
            base = node.this
            while isinstance(base, exp.Paren):
                base = base.this
            if _is_expandarray(base) or base.meta.get("pg_composite") == _EXPANDARRAY:
                field = node.expression.name.lower()
                if field == "n":
                    return INT4
                if field == "x":
                    return INT2
            return TEXT
        if isinstance(node, exp.Window):
            return node.this.meta.get("pg_type", INT8)
        if type(node) in _NUMERIC_ROUNDING and node.this.meta.get("pg_type") == NUMERIC:
            return NUMERIC
        name = _function_name(node)
        if name == _EXPANDARRAY:
            node.meta["pg_composite"] = _EXPANDARRAY
            return RECORD
        if name in _SAME_AS_FIRST_ARGUMENT:
            return next((t for t in child_types if t != UNKNOWN), TEXT)
        if name == "sum":
            first = child_types[0] if child_types else NUMERIC
            return {INT2: INT8, INT4: INT8, INT8: NUMERIC, FLOAT4: FLOAT4, FLOAT8: FLOAT8}.get(first, NUMERIC)
        if name == "avg":
            first = child_types[0] if child_types else NUMERIC
            return FLOAT8 if first in (FLOAT4, FLOAT8) else NUMERIC
        if name == "array_agg":
            return array_oid(child_types[0] if child_types else TEXT)
        if name == "unnest":
            return _element_type(child_types[0] if child_types else TEXT_ARRAY)
        if name is not None:
            return _FUNCTION_TYPES.get(name, UNKNOWN)
        return TEXT


def _is_expandarray(node: exp.Expression) -> bool:
    target = node.expression if isinstance(node, exp.Dot) else node
    return isinstance(target, exp.Anonymous) and target.name.lower() == _EXPANDARRAY


def _resolved(oid: int) -> int:
    return TEXT if oid == UNKNOWN else oid


def _output_name(node: exp.Expression, resolver=None) -> str:
    """PostgreSQL's result-column name for a projection (FigureColname)."""
    if isinstance(node, exp.Alias):
        return _identifier_name(node.args.get("alias"))
    return figure_name(node)


def figure_name(
    node: exp.Expression, call_name: Callable[[exp.Expression], str | None] = _function_name,
) -> str:
    """PostgreSQL's result-column name for an unaliased expression.

    *call_name* names a function call. A caller that has the statement text
    gives the name as the client wrote it.
    """
    name, strength = _figure(node, call_name)
    return name if strength > 0 else "?column?"


def _figure(
    node: exp.Expression, call_name: Callable[[exp.Expression], str | None] = _function_name,
) -> tuple[str | None, int]:
    """PostgreSQL's FigureColnameInternal: (name, strength).

    Strength 2 is a real name (column, function, field); 1 a fallback (a
    cast's type name, "case"); 0 no name ("?column?").
    """
    if isinstance(node, exp.Column):
        return _identifier_name(node.this), 2
    if isinstance(node, exp.Paren):
        return _figure(node.this, call_name)
    if isinstance(node, exp.Cast):
        name, strength = _figure(node.this, call_name)
        if strength <= 1:
            # An array cast is named after its element type.
            target = pg_cast_target_name(node.args["to"]).removesuffix("[]")
            oid = type_oid_by_name(target)
            return (_type_name(oid) if oid is not None else target.split(".")[-1]), 1
        return name, strength
    if isinstance(node, exp.Boolean):
        return "bool", 1  # PostgreSQL parses TRUE as 't'::bool
    if isinstance(node, exp.Case):
        name, strength = _figure(node.args["default"], call_name) if node.args.get("default") is not None else (None, 0)
        if strength <= 1:
            return "case", 1
        return name, strength
    if isinstance(node, exp.Array):
        return "array", 2
    if isinstance(node, exp.Exists):
        return "exists", 2
    if isinstance(node, exp.Subquery):
        # The subquery's own column name, even when that is "?column?".
        inner = node.this
        while isinstance(inner, (exp.SetOperation, exp.Subquery)):
            inner = inner.this
        if isinstance(inner, exp.Values):
            return "column1", 2
        if isinstance(inner, exp.Select) and inner.expressions:
            first = inner.expressions[0]
            if isinstance(first, exp.Alias):
                return _identifier_name(first.args.get("alias")), 2
            return figure_name(first, call_name), 2
        return None, 0
    if isinstance(node, (exp.Bracket, exp.Collate)):
        return _figure(node.this, call_name)
    if isinstance(node, exp.Dot):
        if isinstance(node.expression, exp.Func):
            return _figure(node.expression, call_name)
        return _identifier_name(node.expression), 2
    if isinstance(node, (exp.Window, exp.Filter, exp.WithinGroup)):
        return _figure(node.this, call_name)
    if isinstance(node, exp.Interval):
        return "interval", 1  # INTERVAL '1 day' is a cast to PostgreSQL
    if isinstance(node, exp.AtTimeZone):
        return "timezone", 2  # AT TIME ZONE calls that function
    # mod(a, b) parses to the operator's node; only a written call has a position.
    if "end" not in node.meta and isinstance(node, (
        exp.Literal, exp.Null, exp.Predicate, exp.Binary, exp.Unary, exp.Connector, exp.Not,
    )):
        return None, 0
    name = call_name(node)
    return (name, 2) if name else (None, 0)


# ---------------------------------------------------------------------------
# Translation
# ---------------------------------------------------------------------------

def _rename_relations(tree: exp.Expression, ctes: set[str]) -> None:
    """Catalogue relations -> SQLite tables; drop schema qualifiers."""
    renamed_aliases: dict[str, str] = {}
    for table in list(tree.find_all(exp.Table)):
        if isinstance(table.this, exp.Func):
            name = _function_name(table.this)
            if name == "pg_get_keywords":
                table.set("this", exp.to_identifier("pg_get_keywords"))
                table.set("db", None)
                table.set("catalog", None)
            continue
        schema = table.db or None
        name = table.name
        if not schema and name.lower() in ctes:
            continue
        relation = catalogue_relation(schema, name)
        if relation is None:
            continue
        sqlite_name = relation[0]
        alias = table.args.get("alias")
        if alias is None or not alias.name:
            if sqlite_name != name.lower():
                table.set("alias", exp.TableAlias(this=exp.to_identifier(name.lower())))
            renamed_aliases[f"{(schema or '').lower()}.{name.lower()}"] = name.lower()
        table.set("this", exp.to_identifier(sqlite_name))
        table.set("db", None)
        table.set("catalog", None)
    for column in tree.find_all(exp.Column):
        if column.args.get("db") is not None:
            column.set("db", None)
        if column.args.get("catalog") is not None:
            column.set("catalog", None)


def _broaden_public_schema(tree: exp.Expression, project_schemas: tuple[str, ...]) -> None:
    """Public-schema probes also see project-scoped relations (Bug-5552/5553).

    Semantic relations are listed once, under their project schema. Some JDBC
    clients still probe ``table_schema = 'public'``; for those, the predicate
    is widened to the project schemas, without listing a relation twice.
    """
    if not project_schemas:
        return
    reads_listing = any(
        (t.name.lower() in ("tables", "columns") and (t.db or "").lower() == "information_schema")
        or t.name.lower() == "pg_tables"
        for t in tree.find_all(exp.Table)
    )
    if not reads_listing:
        return
    for eq in list(tree.find_all(exp.EQ)):
        column, literal = eq.this, eq.expression
        if isinstance(literal, exp.Column) and isinstance(column, exp.Literal):
            column, literal = literal, column
        if (
            isinstance(column, exp.Column)
            and column.name.lower() in ("table_schema", "schemaname")
            and isinstance(literal, exp.Literal) and literal.is_string
            and literal.this == "public"
        ):
            eq.replace(exp.Paren(this=exp.In(
                this=column.copy(),
                expressions=[exp.Literal.string("public")] + [exp.Literal.string(s) for s in project_schemas],
            )))


def _alias_projections(tree: exp.Expression) -> None:
    """Name every projection with its PostgreSQL output name in the SQLite SQL.

    SQLite then reports PostgreSQL's names, and ``ORDER BY <output name>``
    resolves to the output column first, as in PostgreSQL.
    """
    for select in tree.find_all(exp.Select):
        new_expressions = []
        for projection in select.expressions:
            if isinstance(projection, exp.Star) or (
                isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
            ):
                new_expressions.append(projection)
                continue
            name = _output_name(projection, None)
            target = projection.this if isinstance(projection, exp.Alias) else projection
            new_expressions.append(exp.alias_(target, exp.to_identifier(name, quoted=True)))
        select.set("expressions", new_expressions)


_TRAILING_TERMINATOR_RE = re.compile(r";\s*$")
# The one pre-parse rewrite. Construct: the reserved word SELECT as a bare
# column alias (``... 'select') as select,``), which PostgreSQL accepts after
# AS and sqlglot 30.8 cannot parse. Sent by Metabase 0.50's
# current-user-table-privileges query. Quoting the alias as the lower-case
# identifier PostgreSQL folds it to keeps the result name unchanged.
_KEYWORD_ALIAS_RE = re.compile(r"\bAS\s+select\b(?=\s*(?:,|\)|$|\bfrom\b))", re.IGNORECASE)


def translate(
    sql: str, project_schemas: tuple[str, ...] = (), *, exact_numeric: bool = False,
) -> TranslatedStatement:
    """Translate one PostgreSQL catalogue statement (cached)."""
    sql = _TRAILING_TERMINATOR_RE.sub("", sql.strip())
    sql = _KEYWORD_ALIAS_RE.sub('AS "select"', sql)
    return _translate_cached(sql, tuple(project_schemas), exact_numeric)


_COMPARISONS = (
    exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NullSafeEQ, exp.NullSafeNEQ,
    exp.Between, exp.In, exp.Case, exp.Nullif, exp.Greatest, exp.Least,
)
_NUMERIC_OPERATORS = {exp.Add: "add", exp.Sub: "sub", exp.Mul: "mul", exp.Div: "div", exp.Mod: "mod"}
_NUMERIC_ROUNDING = {exp.Floor: "floor", exp.Ceil: "ceil", exp.Round: "round"}


def _exact_numeric(tree: exp.Expression) -> exp.Expression:
    """Hold every NUMERIC value of *tree* as exact text under the numeric collation.

    SQLite has no exact decimal. One representation in every clause makes its
    comparisons, ordering, grouping, set operations and MIN/MAX follow the
    collation, which compares the values as decimals; a value of another type
    joins that representation where it meets a NUMERIC.
    """
    for node in reversed(list(tree.walk(bfs=False))):
        if isinstance(node, (exp.Union, exp.Intersect, exp.Except, exp.Values)):
            types = node.meta.get("pg_output_types", ())
            _coerce_outputs(node, types)
            if type(node) is exp.Union and node.args.get("distinct") and NUMERIC in types:
                distinct = _keep_first_duplicate(node)
                tree = distinct if node is tree else tree
        elif isinstance(node, _COMPARISONS):
            _coerce_compared(node)
        if node.meta.get("pg_type") == NUMERIC:
            exact = _exact_numeric_node(node)
            if exact is not None:
                parent, key, index = node.parent, node.arg_key, node.index
                value = _numeric_collated(exact)
                parent.set(key, value, index=index, overwrite=True)
        elif isinstance(node, exp.Div):
            node.set("expression", exp.Anonymous(
                this="tessallite_numeric_nonzero", expressions=[node.expression.copy()],
            ))
    return tree


def _keep_first_duplicate(union: exp.Union) -> exp.Select:
    """``a UNION b`` as DISTINCT over ``a UNION ALL b``: of 2.0 and 2.00, which
    are equal, SQLite's own UNION returns the last one and DISTINCT the first."""
    outer = exp.Select(expressions=[exp.Star()], distinct=exp.Distinct())
    for key in ("with_", "order", "limit", "offset"):
        if union.args.get(key) is not None:
            outer.set(key, union.args[key].pop())
    if union.parent is not None:
        union.replace(outer)
    union.set("distinct", False)
    outer.meta.update(union.meta, pg_distinct_union=True)
    return outer.from_(exp.Subquery(this=union), copy=False)


_QUANTIFIED_NEGATION = {
    exp.EQ: exp.NEQ, exp.NEQ: exp.EQ, exp.GT: exp.LTE, exp.LTE: exp.GT, exp.LT: exp.GTE, exp.GTE: exp.LT,
}


def _quantified_rows(query: exp.Expression) -> exp.Subquery | None:
    """The rows of a quantified query with their one column named, or None when it cannot be named."""
    if not isinstance(query, (exp.Select, exp.SetOperation)) or query.args.get("order"):
        return None
    query = query.copy()
    first = query
    while isinstance(first, exp.SetOperation):
        first = first.this.unnest()   # a set operation takes its names from its first query
    if not isinstance(first, exp.Select) or len(first.expressions) != 1 or first.is_star:
        return None
    first.set("expressions", [exp.alias_(first.expressions[0].unalias(), "quantified_value")])
    return query.subquery("quantified_rows", copy=False)


def _expand_quantified(tree: exp.Expression) -> None:
    """``x > ANY (query)`` and ``x > ALL (query)`` as the EXISTS tests PostgreSQL defines them by.

    ANY is true when one row compares true, unknown when one is unknown, and
    false otherwise. ALL is the negation of ANY over the opposite operator.
    ``= ANY`` and ``<> ALL`` are ``IN`` tests, which the SQLite translation writes.
    """
    for node in list(tree.find_all(*_QUANTIFIED_NEGATION)):
        quantified = node.expression
        every = isinstance(quantified, exp.All)
        if not every and not isinstance(quantified, exp.Any):
            continue
        if type(node) is (exp.NEQ if every else exp.EQ):
            continue
        rows = _quantified_rows(quantified.this.unnest())
        if rows is None:
            continue
        operator = _QUANTIFIED_NEGATION[type(node)] if every else type(node)
        test = operator(this=exp.paren(node.this.copy()), expression=exp.column("quantified_value"))

        def some_row(condition: exp.Expression, rows: exp.Expression = rows) -> exp.Expression:
            return exp.Exists(this=exp.select("1").from_(rows.copy()).where(condition))

        verdict = exp.paren(
            exp.Case()
            .when(some_row(test), exp.Boolean(this=not every))
            .when(some_row(exp.Is(this=exp.paren(test.copy()), expression=exp.Null())), exp.Null())
            .else_(exp.Boolean(this=every))
        )
        if node.arg_key == "expressions" and isinstance(node.parent, exp.Select):
            verdict = exp.alias_(verdict, "?column?", quoted=True)   # a comparison has no name of its own
        node.replace(verdict)


def _numeric_collated(value: exp.Expression) -> exp.Expression:
    # Parenthesised: COLLATE binds tighter than any operator around the value.
    node = exp.Paren(this=exp.Collate(this=value, expression=exp.to_identifier(SQLITE_NUMERIC_COLLATION)))
    node.meta["pg_type"] = NUMERIC
    return node


def _exact_numeric_node(node: exp.Expression) -> exp.Expression | None:
    """The exact-text form of a NUMERIC node, or None where it already has it."""
    parent = node.parent
    if isinstance(node, (exp.Column, exp.Alias, exp.Paren, exp.Select, exp.Union, exp.Intersect, exp.Except)):
        return None   # carries the representation of what it names
    if (
        isinstance(parent, (exp.Window, exp.Filter, exp.WithinGroup, exp.IgnoreNulls, exp.RespectNulls))
        and node.arg_key == "this"
    ) or isinstance(parent, (exp.Limit, exp.Offset, exp.Exists)) or (
        isinstance(node, exp.If) and isinstance(parent, exp.Case)
    ) or (isinstance(node, exp.Subquery) and isinstance(parent, (exp.In, exp.Any, exp.All))):
        return None   # part of a larger construct, not a value of its own
    if isinstance(node, exp.Literal):
        return exp.Anonymous(this="tessallite_numeric", expressions=[exp.Literal.string(node.this)])
    if isinstance(node, exp.Cast):
        arguments = [node.this.copy(), *(p.this.copy() for p in node.args["to"].expressions)]
        if len(arguments) == 2:
            arguments.append(exp.Literal.number(0))
        return exp.Anonymous(this="tessallite_numeric", expressions=arguments)
    if type(node) in _NUMERIC_OPERATORS:
        return exp.Anonymous(
            this=f"tessallite_numeric_{_NUMERIC_OPERATORS[type(node)]}",
            expressions=[node.this.copy(), node.expression.copy()],
        )
    if type(node) in _NUMERIC_ROUNDING:
        places = node.args.get("decimals")
        return exp.Anonymous(
            this=f"tessallite_numeric_{_NUMERIC_ROUNDING[type(node)]}",
            expressions=[node.this.copy(), *([places.copy()] if places is not None else [])],
        )
    if isinstance(node, exp.Neg):
        return exp.Anonymous(this="tessallite_numeric_sub", expressions=[
            exp.Literal.string("0"), node.this.copy(),
        ])
    return exp.Anonymous(this="tessallite_numeric", expressions=[node.copy()])


def _coerce_numeric(node: exp.Expression, target: int) -> None:
    """Give a value the representation of the *target* type it is combined as."""
    if isinstance(node, exp.Alias):
        return _coerce_numeric(node.this, target)
    oid = node.meta.get("pg_type")
    if target == NUMERIC and (oid == UNKNOWN or oid in (INT2, INT4, INT8)):
        value = _numeric_collated(exp.Anonymous(this="tessallite_numeric", expressions=[node.copy()]))
    elif target in (FLOAT4, FLOAT8) and oid == NUMERIC:
        value = exp.Cast(this=node.copy(), to=exp.DataType.build("double precision", dialect="postgres"))
        value.meta["pg_type"] = target
    else:
        return None
    node.replace(value)


def _coerce_compared(node: exp.Expression) -> None:
    """Compare a NUMERIC with an integer or literal as NUMERIC, with a float as a float."""
    if isinstance(node, exp.Case):
        if node.this is None:
            return
        operands = [node.this, *(branch.this for branch in node.args["ifs"])]
    elif isinstance(node, exp.Between):
        operands = [node.this, node.args["low"], node.args["high"]]
    else:
        operands = [node.this, *([node.expression] if node.args.get("expression") else node.expressions)]
    query = node.args.get("query") if isinstance(node, exp.In) else None
    types = {operand.meta.get("pg_type") for operand in [*operands, query] if operand is not None}
    if NUMERIC not in types:
        return
    target = FLOAT8 if types & {FLOAT4, FLOAT8} else NUMERIC
    for operand in operands:
        _coerce_numeric(operand, target)
    if query is not None:
        _coerce_outputs(query, (target,))


def _coerce_outputs(query: exp.Expression, types: tuple[int, ...]) -> None:
    """Give every row source of *query* the representation of its output types."""
    if not any(oid in (NUMERIC, FLOAT4, FLOAT8) for oid in types):
        return
    if isinstance(query, (exp.Subquery, exp.Paren)):
        _coerce_outputs(query.this, types)
    elif isinstance(query, (exp.Union, exp.Intersect, exp.Except)):
        _coerce_outputs(query.left, types)
        _coerce_outputs(query.right, types)
    elif isinstance(query, exp.Values):
        for row in query.expressions:
            for item, oid in zip(row.expressions, types):
                _coerce_numeric(item, oid)
    elif "pg_distinct_union" in query.meta:
        _coerce_outputs(query.args["from_"].this, types)
    elif isinstance(query, exp.Select):
        if any(projection.is_star for projection in query.expressions):
            outputs = query.meta.get("pg_outputs", ())
            if tuple(output.oid for output in outputs) == types:
                return
            if len(query.expressions) != 1:
                raise CatalogueTranslationError("a set operation over * needs its columns named")
            columns = []
            for output in outputs:
                column = exp.column(exp.to_identifier(output.name, quoted=True))
                column.meta["pg_type"] = output.oid
                columns.append(exp.alias_(column, output.name, quoted=True))
            query.set("expressions", columns)
        for projection, oid in zip(list(query.expressions), types):
            _coerce_numeric(projection, oid)


@lru_cache(maxsize=512)
def _translate_cached(
    sql: str, project_schemas: tuple[str, ...], exact_numeric: bool,
) -> TranslatedStatement:
    try:
        statements = sqlglot.parse(sql, read=PgCataloguePostgres)
    except sqlglot.errors.SqlglotError as exc:
        raise CatalogueTranslationError(f"cannot parse statement: {_first_line(exc)}") from exc
    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        raise CatalogueTranslationError("one statement expected")
    tree = statements[0]
    # SQLite requires LIMIT with OFFSET; PostgreSQL does not. Preserve the
    # original zero-row/cardinality semantics for table-free scalar statements.
    if isinstance(tree, exp.Select) and tree.args.get("offset") is not None and tree.args.get("limit") is None:
        tree.set("limit", exp.Limit(expression=exp.Literal.number(-1)))
    _expand_quantified(tree)
    resolver = _Resolver()
    try:
        columns = resolver.query(tree, None)
    except UntranslatableConstruct as exc:
        raise CatalogueTranslationError(str(exc)) from exc
    # Resolve the PostgreSQL VALUES shape before rewriting its rows for SQLite.
    # SQLite drops named columns on a VALUES table alias, so express the same
    # rows as a derived SELECT after the resolver has checked type and width.
    for values in list(tree.find_all(exp.Values)):
        if not isinstance(values.parent, (exp.From, exp.Join)) or not values.expressions:
            continue
        alias = values.args.get("alias")
        names = [column.name for column in alias.columns] if alias and alias.columns else [
            f"column{i + 1}" for i in range(len(values.expressions[0].expressions))
        ]
        rows = [exp.Select(expressions=[
            exp.alias_(item.copy(), names[i]) for i, item in enumerate(row.expressions)
        ]) for row in values.expressions]
        source = rows[0]
        for row in rows[1:]:
            source = exp.Union(this=source, expression=row, distinct=False)
        source.meta["pg_output_types"] = values.meta.get("pg_output_types", ())
        values.replace(exp.Subquery(
            this=source,
            alias=exp.TableAlias(this=alias.this.copy()) if alias else None,
        ))
    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    _broaden_public_schema(tree, project_schemas)
    _rename_relations(tree, ctes)
    _alias_projections(tree)
    if exact_numeric:
        tree = _exact_numeric(tree)
    try:
        sqlite_sql = translate_pg_catalogue_to_sqlite(tree)
    except UntranslatableConstruct as exc:
        raise CatalogueTranslationError(str(exc)) from exc
    return TranslatedStatement(sqlite_sql, tuple(columns))


def _first_line(exc: Exception) -> str:
    return str(exc).splitlines()[0] if str(exc) else type(exc).__name__
