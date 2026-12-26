"""PostgreSQL catalogue SQL -> SQLite, through sqlglot (Bug-10539).

Sibling of ``shared/sqlglot_compat.py`` (which registers it). The JDBC gateway
answers BI tools' PostgreSQL metadata statements from an in-memory SQLite
imitation of ``pg_catalog`` / ``information_schema``. Project SQL rule 1 puts
dialect translation in ``sqlglot``; this module is the extension that covers
the PostgreSQL-only catalogue constructs ``sqlglot`` does not translate to
SQLite by itself:

* casts to ``regclass`` / ``regtype`` / ``regproc`` / ``regnamespace`` /
  ``oid`` / ``"char"`` / array types, and reg* values cast back to text;
* ``= ANY(...)`` and ``<> ALL(...)`` over array literals, array columns and
  subqueries;
* ``ARRAY[...]`` constructors and array subscripts;
* ``~``, ``!~``, ``~*``, ``!~*`` and ``OPERATOR(pg_catalog.~)``;
* ``E'...'`` strings;
* ``current_schemas(true)[1]``, ``session_user``, ``current_catalog`` and the
  other SQL value functions;
* the set-returning ``generate_series``, ``unnest``, ``generate_subscripts`` and
  ``information_schema._pg_expandarray`` (with its ``.n`` / ``.x`` fields).

Representation contract with the SQLite side (the gateway's ``CatalogueDB``):

* booleans are stored as INTEGER 0/1;
* reg* and oid values are stored as INTEGER OIDs;
* arrays are stored in PostgreSQL's text form (``{a,b}``; ``int2vector`` and
  ``oidvector`` as ``1 2``) and handled by registered ``pg_array_*``
  functions;
* the gateway registers the functions this module emits
  (``pg_regex_match``, ``pg_array``, ``pg_array_element``,
  ``pg_array_contains``, ``pg_array_json``, ``pg_series_json``,
  ``pg_reg*_in`` / ``pg_reg*_out``, ``current_schemas`` ...).

Type-aware rewrites read the PostgreSQL type OID the caller stored in
``node.meta["pg_type"]`` before calling :func:`translate`.

A construct this module cannot translate raises :class:`UntranslatableConstruct`
naming it; the caller turns that into an error, never an empty result.
"""
from __future__ import annotations

from sqlglot import exp
from sqlglot.dialects.postgres import Postgres
from sqlglot.dialects.sqlite import SQLite
from sqlglot.tokens import TokenType


class UntranslatableConstruct(Exception):
    """A PostgreSQL construct with no SQLite translation."""

    def __init__(self, construct: str):
        super().__init__(f"unsupported PostgreSQL construct: {construct}")
        self.construct = construct


# Type OIDs (PostgreSQL built-ins) used by the type-aware rewrites.
BOOL = 16
_TEXT_TYPES = {19, 25, 1043}  # name, text, varchar
_VECTOR_TYPES = {22, 30}  # int2vector, oidvector
REG_TYPES = {
    24: "regproc", 2202: "regprocedure", 2203: "regoper", 2204: "regoperator",
    2205: "regclass", 2206: "regtype", 4089: "regnamespace", 4096: "regrole",
    3734: "regconfig", 3769: "regdictionary", 4191: "regcollation",
}
REG_TYPE_OIDS = {name: oid for oid, name in REG_TYPES.items()}
_TEXT_LIKE_CAST_TARGETS = {"text", "name", "varchar", "char", "bpchar", "character varying"}
_INTEGER_CAST_TARGETS = {
    "oid", "int", "int2", "int4", "int8", "integer", "smallint", "bigint",
    "xid", "cid", "xid8",
}
_FLOAT_CAST_TARGETS = {"float4", "float8", "real", "double precision", "double", "float"}
_REGEX_OPERATORS = {"~": (0, False), "~*": (1, False), "!~": (0, True), "!~*": (1, True)}
_PLAIN_OPERATORS = {
    "=": exp.EQ, "<>": exp.NEQ, "!=": exp.NEQ, "<": exp.LT, "<=": exp.LTE,
    ">": exp.GT, ">=": exp.GTE,
}
_IGNORED_COLLATIONS = {"c", "posix", "default", "pg_catalog.default", "ucs_basic"}
# The SQLite collation the catalogue registers to compare exact NUMERIC text.
SQLITE_NUMERIC_COLLATION = "tessallite_numeric"
_CATALOGUE_SCHEMAS = {"pg_catalog", "information_schema"}


def pg_type_of(node: exp.Expression | None) -> int | None:
    return node.meta.get("pg_type") if node is not None and node.meta else None


def cast_target_name(to: exp.Expression) -> str:
    """PostgreSQL spelling of a cast target, lower case, ``pg_catalog.`` dropped.

    Arrays are spelled ``elem[]``. The catalogue parser records the quoted
    spelling because sqlglot otherwise normalises both ``"char"`` and bare
    ``char`` to the same CHAR node.
    """
    if isinstance(to, exp.ObjectIdentifier):
        return str(to.this).lower()
    if isinstance(to, exp.DataType):
        if to.this == exp.DType.ARRAY and to.expressions:
            return cast_target_name(to.expressions[0]) + "[]"
        if to.this == exp.DType.USERDEFINED:
            kind = to.args.get("kind")
            name = kind.sql("postgres") if kind is not None else to.sql("postgres")
            name = name.lower().replace('"', "")
            if name.startswith("pg_catalog."):
                name = name[len("pg_catalog."):]
            if name.endswith("[]"):
                return name
            if name.startswith("_"):
                return name[1:] + "[]"
            return name
        if to.this == exp.DType.CHAR:
            return "char" if to.meta.get("pg_quoted_char") else "bpchar"
        name = to.sql("postgres").lower()
        return {
            "int": "int4", "smallint": "int2", "bigint": "int8", "boolean": "bool",
            "double precision": "float8", "real": "float4", "decimal": "numeric",
            "timestamptz": "timestamptz",
        }.get(name, name.split("(")[0].strip())
    return to.sql("postgres").lower()


def _fn(name: str, *args: exp.Expression) -> exp.Anonymous:
    return exp.Anonymous(this=name, expressions=list(args))


def _sqlite_cast(value: exp.Expression, sqlite_type: str) -> exp.Cast:
    # (not exp.cast(): it folds casts and trips over ObjectIdentifier targets)
    return exp.Cast(this=value, to=exp.DataType.build(sqlite_type))


def _string(value: str) -> exp.Literal:
    return exp.Literal.string(value)


# ---------------------------------------------------------------------------
# Rewrites (each returns the replacement node; applied bottom-up)
# ---------------------------------------------------------------------------

def _strip_catalogue_schema(node: exp.Expression) -> exp.Expression:
    """``pg_catalog.fn(...)`` / ``information_schema.fn(...)`` -> ``fn(...)``."""
    if (
        isinstance(node, exp.Dot)
        and isinstance(node.this, exp.Identifier)
        and node.this.name.lower() in _CATALOGUE_SCHEMAS
        and isinstance(node.expression, exp.Func)
    ):
        inner = node.expression
        inner.meta.update(node.meta or {})
        return inner
    return node


def _bool_literal(node: exp.Expression) -> exp.Expression | None:
    """A string literal spelling a PostgreSQL boolean, as 1 / 0."""
    if isinstance(node, exp.Literal) and node.is_string:
        value = node.this.strip().lower()
        if value in ("t", "true", "y", "yes", "on", "1"):
            return exp.Literal.number(1)
        if value in ("f", "false", "n", "no", "off", "0"):
            return exp.Literal.number(0)
    return None


def _rewrite_cast(node: exp.Cast) -> exp.Expression:
    target = cast_target_name(node.args["to"])
    value = node.this
    source_type = pg_type_of(value)
    if target in REG_TYPE_OIDS:
        if isinstance(value, exp.Literal) and value.is_string:
            return _fn(f"pg_{target}_in", value)
        if source_type in _TEXT_TYPES:
            return _fn(f"pg_{target}_in", value)
        return value  # an OID stays an OID
    if target in _INTEGER_CAST_TARGETS:
        if isinstance(value, exp.Literal) and value.is_string and not value.this.strip().lstrip("-").isdigit():
            raise UntranslatableConstruct(f"cast of {value.sql('postgres')} to {target}")
        return _sqlite_cast(value, "INTEGER")
    if target == "bool":
        literal = _bool_literal(value)
        return literal if literal is not None else value
    if target in _TEXT_LIKE_CAST_TARGETS:
        if source_type in REG_TYPES:
            return _fn(f"pg_{REG_TYPES[source_type]}_out", value)
        if source_type == BOOL:
            return _fn("pg_bool_text", value)  # PostgreSQL: true::text = 'true'
        return _sqlite_cast(value, "TEXT")
    if target in _FLOAT_CAST_TARGETS or target == "numeric":
        return _sqlite_cast(value, "REAL" if target != "numeric" else "NUMERIC")
    if target.endswith("[]") or target in (
        "int2vector", "oidvector", "pg_node_tree", "aclitem", "unknown", "anyarray",
        "information_schema.sql_identifier", "information_schema.character_data",
        "information_schema.cardinal_number", "information_schema.yes_or_no",
        "date", "timestamp", "timestamptz", "time", "timetz", "interval", "json",
        "jsonb", "bytea", "uuid", "inet",
    ):
        # Arrays and vectors are held in their PostgreSQL text form; the other
        # types have no distinct SQLite storage in the catalogue.
        return value
    raise UntranslatableConstruct(f"cast to {target}")


def _array_operand(node: exp.Expression) -> exp.Expression:
    """Strip one Paren around an ANY / ALL operand."""
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _rewrite_quantified(node: exp.Expression) -> exp.Expression:
    """``x = ANY(arr)`` / ``x <> ALL(arr)`` (and the ``!=`` spelling)."""
    if isinstance(node, exp.EQ) and isinstance(node.expression, exp.Any):
        negate = False
    elif isinstance(node, exp.NEQ) and (
        isinstance(node.expression, exp.All)
        or (isinstance(node.expression, exp.Anonymous) and node.expression.name.upper() == "ALL")
    ):
        negate = True
    else:
        return node
    quantified = node.expression
    operand = quantified.this if not isinstance(quantified, exp.Anonymous) else (
        quantified.expressions[0] if quantified.expressions else None
    )
    if operand is None:
        raise UntranslatableConstruct("empty ANY / ALL")
    operand = _array_operand(operand)
    left = node.this
    if isinstance(operand, (exp.Select, exp.Union)) or isinstance(operand, exp.Subquery):
        query = operand.this if isinstance(operand, exp.Subquery) else operand
        result = exp.In(this=left, query=exp.Subquery(this=query))
    elif isinstance(operand, exp.Array):
        result = exp.In(this=left, expressions=list(operand.expressions))
    else:
        result = _fn("pg_array_contains", operand, left)
    return exp.Not(this=result) if negate else result


def _rewrite_regex(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.RegexpILike):
        return _fn("pg_regex_match", node.this, node.expression, exp.Literal.number(1))
    if isinstance(node, exp.RegexpLike):
        return _fn("pg_regex_match", node.this, node.expression, exp.Literal.number(0))
    if isinstance(node, exp.Operator):
        operator = str(node.args.get("operator") or "").strip()
        if operator.lower().startswith("pg_catalog."):
            operator = operator[len("pg_catalog."):]
        if operator in _REGEX_OPERATORS:
            insensitive, negate = _REGEX_OPERATORS[operator]
            call = _fn("pg_regex_match", node.this, node.expression, exp.Literal.number(insensitive))
            return exp.Not(this=call) if negate else call
        if operator in _PLAIN_OPERATORS:
            return _PLAIN_OPERATORS[operator](this=node.this, expression=node.expression)
        raise UntranslatableConstruct(f"OPERATOR({node.args.get('operator')})")
    return node


def _rewrite_array(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.ArrayAgg) and pg_type_of(node.this) == BOOL:
        # an array holds its elements' text: PostgreSQL writes a boolean t / f
        holder, key = node, "this"
        while isinstance(holder.args[key], (exp.Order, exp.Distinct)):
            holder = holder.args[key]
            key = "expressions" if isinstance(holder, exp.Distinct) else "this"
        value = holder.args[key][0] if key == "expressions" else holder.args[key]
        text = exp.Case(ifs=[
            exp.If(this=value.copy(), true=exp.Literal.string("t")),
            exp.If(this=exp.Not(this=exp.Paren(this=value.copy())), true=exp.Literal.string("f")),
        ])
        holder.set(key, [text] if key == "expressions" else text)
        return node
    if isinstance(node, exp.Array):
        subquery = _array_subquery(node)
        if subquery is not None:
            return subquery
        return _fn("pg_array", *node.expressions)
    if isinstance(node, exp.DPipe) and (
        node.this.meta.get("pg_is_array") or node.expression.meta.get("pg_is_array")
    ):
        # array || array / array || element / element || array
        return _fn(
            "pg_array_cat", node.this, node.expression,
            exp.Literal.number(1 if node.this.meta.get("pg_is_array") else 0),
            exp.Literal.number(1 if node.expression.meta.get("pg_is_array") else 0),
        )
    if isinstance(node, exp.Bracket):
        if len(node.expressions) != 1 or isinstance(node.expressions[0], exp.Slice):
            raise UntranslatableConstruct("array slice")
        # Parsed with PgCataloguePostgres: the subscript is as written.
        return _fn("pg_array_element", node.this, node.expressions[0])
    return node


def _rewrite_value_function(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.CurrentSchema):
        return _fn("current_schema")
    if isinstance(node, (exp.CurrentUser, exp.SessionUser)):
        return _fn("session_user_fn")
    if isinstance(node, exp.CurrentCatalog):
        return _fn("current_database")
    if isinstance(node, exp.CurrentSchemas):
        return _fn("current_schemas", node.this if node.this is not None else exp.true())
    if isinstance(node, exp.CurrentVersion):
        return _fn("version")
    if isinstance(node, exp.Anonymous) and node.name.lower() == "json_build_object":
        # each value with its PostgreSQL type, which SQLite does not keep
        arguments = []
        for index, argument in enumerate(node.expressions):
            arguments.append(argument)
            if index % 2:
                arguments.append(exp.Literal.number(pg_type_of(argument) or 0))
        return _fn("pg_json_build_object", *arguments)
    if isinstance(node, exp.ArraySize):
        return _fn("array_length", node.this, node.args.get("expression") or exp.Literal.number(1))
    if isinstance(node, exp.ByteString):
        from shared.sqlglot_compat import postgres_text_literal

        return postgres_text_literal(node)
    if isinstance(node, exp.Collate):
        collation = node.expression.sql("postgres").replace('"', "").lower()
        if collation in _IGNORED_COLLATIONS:
            return node.this
        if collation == SQLITE_NUMERIC_COLLATION:
            return node
        raise UntranslatableConstruct(f"COLLATE {node.expression.sql('postgres')}")
    return node


def _rewrite_boolean_comparison(node: exp.Expression) -> exp.Expression:
    """``bool_column = 't'`` -> ``bool_column = 1`` (booleans are 0/1)."""
    if isinstance(node, (exp.EQ, exp.NEQ)):
        for side, other in (("this", "expression"), ("expression", "this")):
            if pg_type_of(node.args.get(other)) == BOOL:
                literal = _bool_literal(node.args.get(side))
                if literal is not None:
                    node.set(side, literal)
    return node


def _rewrite_boolean_context(node: exp.Expression) -> exp.Expression:
    """A string literal operand of AND / OR / NOT is a boolean in PostgreSQL
    (a bound boolean parameter arrives as ``'t'``)."""
    if isinstance(node, (exp.And, exp.Or)):
        for side in ("this", "expression"):
            literal = _bool_literal(node.args.get(side))
            if literal is not None:
                node.set(side, literal)
    elif isinstance(node, exp.Not):
        literal = _bool_literal(node.this)
        if literal is not None:
            node.set("this", literal)
    return node


def _rewrite_composite_field(node: exp.Expression) -> exp.Expression:
    """``(column).x`` over an expanded ``_pg_expandarray`` value.

    The expansion is flattened to its element (``x``) where it is produced
    (see :func:`_expand_set_returning`), so a field access on a column is the
    column itself; ``.n`` is only valid where the expansion is produced.
    """
    if isinstance(node, exp.Dot) and isinstance(node.expression, exp.Identifier):
        base = node.this
        while isinstance(base, exp.Paren):
            base = base.this
        if isinstance(base, exp.Column) and base.meta.get("pg_composite") == "_pg_expandarray":
            if node.expression.name.lower() == "x":
                return base
            raise UntranslatableConstruct(f"field {node.expression.name} of _pg_expandarray")
    return node


_REWRITES = (
    _strip_catalogue_schema,
    _rewrite_value_function,
    _rewrite_regex,
    _rewrite_quantified,
    _rewrite_boolean_comparison,
    _rewrite_boolean_context,
    _rewrite_composite_field,
)


# ---------------------------------------------------------------------------
# Set-returning functions
# ---------------------------------------------------------------------------

def _expandarray_call(node: exp.Expression) -> exp.Expression | None:
    """The array argument of ``information_schema._pg_expandarray(arr)``."""
    target = node
    if isinstance(target, exp.Dot) and isinstance(target.expression, exp.Anonymous):
        target = target.expression
    if isinstance(target, exp.Anonymous) and target.name.lower() == "_pg_expandarray":
        if len(target.expressions) != 1:
            raise UntranslatableConstruct("_pg_expandarray with more than one argument")
        return target.expressions[0]
    return None


def _add_rows(select: exp.Select, source: exp.Expression, alias: str) -> None:
    """Repeat *select*'s rows for every element of the JSON list *source*."""
    table = exp.Table(
        this=_fn("json_each", source), alias=exp.TableAlias(this=exp.to_identifier(alias)),
    )
    if select.args.get("from_") is None:
        select.set("from_", exp.From(this=table))
    else:
        select.append("joins", exp.Join(this=table, kind="CROSS"))


def _expand_set_returning(select: exp.Select, counter: list[int]) -> None:
    """Rewrite ``_pg_expandarray(arr)`` in *select*'s projections to a join.

    ``SELECT (_pg_expandarray(a)).n, _pg_expandarray(a) AS k ... FROM t`` in
    PostgreSQL returns one row per array element (the set-returning function
    runs in the select list). SQLite gets the same rows by joining
    ``json_each(pg_array_json(a))``: ``.n`` is ``key + 1`` and the composite
    value is flattened to its element ``.x`` (``value``).
    """
    expansions: dict[str, str] = {}

    def alias_for(argument: exp.Expression) -> str:
        key = argument.sql("postgres")
        if key not in expansions:
            counter[0] += 1
            alias = f"_pg_ea{counter[0]}"
            expansions[key] = alias
            _add_rows(select, _fn("pg_array_json", argument.copy()), alias)
        return expansions[key]

    for projection in list(select.expressions):
        for node in list(projection.walk()):
            if isinstance(node, exp.Dot) and isinstance(node.expression, exp.Identifier):
                base = node.this
                while isinstance(base, exp.Paren):
                    base = base.this
                argument = _expandarray_call(base)
                if argument is None:
                    continue
                alias = alias_for(argument)
                field = node.expression.name.lower()
                if field == "n":
                    node.replace(exp.Paren(this=exp.Add(
                        this=exp.column("key", alias), expression=exp.Literal.number(1),
                    )))
                elif field == "x":
                    node.replace(exp.column("value", alias))
                else:
                    raise UntranslatableConstruct(f"field {field} of _pg_expandarray")
        for node in list(projection.walk()):
            argument = _expandarray_call(node)
            if argument is not None and not isinstance(node.parent, exp.Dot):
                node.replace(exp.column("value", alias_for(argument)))


def _select_list_set_call(
    node: exp.Expression,
) -> tuple[exp.Expression, exp.Expression | None] | None:
    """``unnest(arr)`` as (array, None), ``generate_subscripts(arr, dim)`` as (array, dim)."""
    if isinstance(node, exp.Dot) and isinstance(node.this, exp.Identifier) \
            and node.this.name.lower() in _CATALOGUE_SCHEMAS:
        node = node.expression
    if isinstance(node, exp.Explode):
        return node.this, None
    if not isinstance(node, exp.Anonymous):
        return None
    name, arguments = node.name.lower(), node.expressions
    if name == "unnest" and len(arguments) == 1:
        return arguments[0], None
    if name == "generate_subscripts":
        if len(arguments) != 2:
            raise UntranslatableConstruct("generate_subscripts without an array and a dimension")
        return arguments[0], arguments[1]
    return None


def _set_call_length(array: exp.Expression, dimension: exp.Expression | None) -> exp.Expression:
    """How many rows one call returns; the catalogue's arrays have one dimension."""
    length = _fn("json_array_length", _fn("pg_array_json", array.copy()))
    if dimension is None:
        return length
    is_first = exp.EQ(this=_sqlite_cast(dimension.copy(), "INTEGER"), expression=exp.Literal.number(1))
    return exp.Case(ifs=[exp.If(this=is_first, true=length)], default=exp.Literal.number(0))


def _expand_select_list_sets(select: exp.Select, counter: list[int]) -> None:
    """Rewrite ``unnest`` / ``generate_subscripts`` in *select*'s projections.

    PostgreSQL runs the set-returning functions of one select list side by
    side: one row per position of the longest array, NULL past the end of a
    shorter one. SQLite joins that row number and reads each array at it.
    """
    calls = [
        (node, call) for projection in select.expressions for node in list(projection.walk(
            prune=lambda n: isinstance(n, (exp.Select, exp.Subquery)),
        ))
        if not (isinstance(node.parent, exp.Dot) and node.parent.expression is node)
        and (call := _select_list_set_call(node)) is not None
    ]
    if not calls:
        return
    if select.args.get("group") is not None or any(
        projection.find(exp.AggFunc) for projection in select.expressions
    ):
        raise UntranslatableConstruct("a set-returning function beside an aggregate or GROUP BY")
    counter[0] += 1
    row = exp.column("value", f"_pg_set{counter[0]}")
    lengths = {length.sql("postgres"): length for length in (_set_call_length(*call) for _node, call in calls)}
    longest = next(iter(lengths.values())) if len(lengths) == 1 else exp.Anonymous(
        this="max", expressions=list(lengths.values()),
    )
    rows = _fn("pg_series_json", exp.Literal.number(1), longest, exp.Literal.number(1))
    _add_rows(select, rows, f"_pg_set{counter[0]}")
    for node, (array, dimension) in calls:
        # A vector counts from 0, an array from 1 (``pg_array_element``).
        position = row.copy()
        if pg_type_of(array) in _VECTOR_TYPES:
            position = exp.Paren(this=exp.Sub(this=position, expression=exp.Literal.number(1)))
        if dimension is None:
            value = _fn("pg_array_element", array.copy(), position)
        else:
            value = exp.Case(ifs=[exp.If(
                this=exp.LTE(this=row.copy(), expression=_set_call_length(array, dimension)), true=position,
            )])
        node.replace(value)


def _series_table(node: exp.Expression) -> exp.Expression:
    """A set-returning function in FROM, as a ``json_each`` subquery.

    ``generate_series(a, b [, step])``, ``unnest(arr)`` and
    ``pg_partition_ancestors(rel)`` (the relation itself: the catalogue lists
    no partitions), each with an optional ``AS alias(col [, ord])`` and
    ``WITH ORDINALITY``.
    """
    function = node.this if isinstance(node, exp.Table) else node
    alias = node.args.get("alias")
    alias_name = alias.name if alias is not None and alias.name else None
    columns = [c.name for c in alias.columns] if alias is not None and alias.columns else []
    ordinality = bool(node.args.get("ordinality")) if isinstance(node, exp.Table) else False
    name = function.name.lower() if isinstance(function, exp.Anonymous) else ""
    if isinstance(function, (exp.ExplodingGenerateSeries, exp.GenerateSeries)) or name == "generate_series":
        default = "generate_series"
        if isinstance(function, exp.Anonymous):
            start, end, *rest = function.expressions
            step = rest[0] if rest else exp.Literal.number(1)
        else:
            start, end = function.args["start"], function.args["end"]
            step = function.args.get("step") or exp.Literal.number(1)
        source = _fn("pg_series_json", start, end, step)
    elif isinstance(function, (exp.Unnest, exp.Explode)) or name == "unnest":
        arrays = [function.this] if isinstance(function, exp.Explode) else list(function.expressions)
        if len(arrays) != 1:
            raise UntranslatableConstruct("unnest of several arrays")
        default = "unnest"
        source = _fn("pg_array_json", arrays[0])
    elif name == "pg_partition_ancestors":
        default = "relid"
        source = _fn("pg_array_json", _fn("pg_array", *function.expressions))
    else:
        return node
    column = columns[0] if columns else (alias_name or default)
    projections = [exp.alias_(exp.column("value"), column, quoted=True)]
    if ordinality:
        ordinal = columns[1] if len(columns) > 1 else "ordinality"
        projections.append(exp.alias_(
            exp.Add(this=exp.column("key"), expression=exp.Literal.number(1)), ordinal, quoted=True,
        ))
    inner = exp.select(*projections).from_(exp.Table(this=_fn("json_each", source)))
    return exp.Subquery(
        this=inner,
        alias=exp.TableAlias(this=exp.to_identifier(alias_name or column, quoted=True)),
    )


def _array_subquery(node: exp.Array) -> exp.Expression | None:
    """``ARRAY(SELECT x ...)`` -> ``(SELECT pg_array_agg(value) FROM (SELECT x AS value ...))``."""
    if len(node.expressions) != 1:
        return None
    query = node.expressions[0]
    if isinstance(query, exp.Subquery):
        query = query.this
    if not isinstance(query, exp.Select):
        return None
    if len(query.expressions) != 1:
        raise UntranslatableConstruct("ARRAY(subquery) with more than one column")
    projection = query.expressions[0]
    target = projection.this if isinstance(projection, exp.Alias) else projection
    query.set("expressions", [exp.alias_(target, "value", quoted=True)])
    return exp.Subquery(this=exp.select(
        _fn("pg_array_agg", exp.column("value", quoted=True))
    ).from_(exp.Subquery(this=query, alias=exp.TableAlias(this=exp.to_identifier("_pg_arr")))))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _rewrite_node(node: exp.Expression) -> exp.Expression:
    for rewrite in _REWRITES:
        node = rewrite(node)
    if isinstance(node, exp.Cast):
        value = node.this
        node = _rewrite_cast(node)
        if node is value:  # the cast changes nothing: its operand is next in line
            return _rewrite_node(node)
    return _rewrite_array(node)


def _rewrite_tree(node: exp.Expression) -> exp.Expression:
    """Pre-order rewrite that also visits the children of a replacement.

    (``Expression.transform`` does not descend into a node it replaced, so a
    construct nested under a rewritten one would be left untranslated.)
    Pre-order keeps each rewrite's view of the original, type-annotated
    children (``t.oid::regtype::text`` sees the inner regtype cast).
    """
    node = _rewrite_node(node)
    for key, value in list(node.args.items()):
        if isinstance(value, exp.Expression):
            node.set(key, _rewrite_tree(value))
        elif isinstance(value, list):
            node.set(key, [
                _rewrite_tree(item) if isinstance(item, exp.Expression) else item
                for item in value
            ])
    return node


class PgCataloguePostgres(Postgres):
    """PostgreSQL parsing for catalogue statements.

    ``INDEX_OFFSET`` 0 keeps every subscript exactly as written: the stock
    dialect shifts a subscript to 0-based only when it can type the base as
    an array, which differs between ``indkey[0]`` and ``(x::int2vector)[0]``.
    The SQLite side resolves subscripts itself (``pg_array_element``: 1-based
    arrays, 0-based vectors).
    """

    INDEX_OFFSET = 0
    # Reuse the stock tokenizer: a regenerated subclass loses the E''-string
    # escape settings the dialect metaclass derives for Postgres.
    Tokenizer = Postgres.Tokenizer

    class Parser(Postgres.Parser):
        def _parse_types(self, *args, **kwargs):
            quoted_char = (
                self._curr.token_type == TokenType.IDENTIFIER
                and self._curr.text.lower() == "char"
            )
            parsed = super()._parse_types(*args, **kwargs)
            if quoted_char and isinstance(parsed, exp.DataType) and parsed.this == exp.DType.CHAR:
                parsed.meta["pg_quoted_char"] = True
            return parsed

    class Generator(Postgres.Generator):
        def datatype_sql(self, expression: exp.DataType) -> str:
            # CHAR alone would read back as character(1).
            if expression.meta.get("pg_quoted_char"):
                return '"char"'
            return super().datatype_sql(expression)


class PgCatalogueSQLite(SQLite):
    """SQLite generation for translated catalogue statements."""

    class Generator(SQLite.Generator):
        TRANSFORMS = {
            **SQLite.Generator.TRANSFORMS,
            exp.Boolean: lambda self, e: "1" if e.this else "0",
            # now() / CURRENT_TIMESTAMP carry the time zone (registered now())
            exp.CurrentTimestamp: lambda self, e: "now()",
            exp.CurrentTime: lambda self, e: "tessallite_current_time()",
        }


def translate(tree: exp.Expression) -> str:
    """Translate a parsed (postgres) catalogue statement to SQLite SQL.

    *tree* is modified in place. Raises :class:`UntranslatableConstruct`.
    """
    # Bug-11054: PostgreSQL LIKE defaults to backslash escaping; SQLite does
    # not. Preserve driver metadata patterns without replacing explicit ESCAPE.
    for pattern in list(tree.find_all(exp.Like, exp.ILike)):
        if not isinstance(pattern.parent, exp.Escape):
            pattern.replace(exp.Escape(
                this=pattern.copy(), expression=exp.Literal.string("\\"),
            ))
    counter = [0]
    for select in list(tree.find_all(exp.Select)):
        _expand_set_returning(select, counter)
        _expand_select_list_sets(select, counter)
    for column in list(tree.find_all(exp.Column)):
        # a system column resolved to a constant (``tableoid``)
        if "pg_literal" in (column.meta or {}):
            column.replace(exp.Literal.number(column.meta["pg_literal"]))
    for table in list(tree.find_all(exp.Table)):
        if isinstance(table.this, exp.Func):
            replacement = _series_table(table)
            if replacement is not table:
                table.replace(replacement)
    for unnest in list(tree.find_all(exp.Unnest)):
        if isinstance(unnest.parent, (exp.From, exp.Join)):
            unnest.replace(_series_table(unnest))

    tree = _rewrite_tree(tree)
    return tree.sql(dialect=PgCatalogueSQLite)
