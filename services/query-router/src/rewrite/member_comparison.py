"""Lower governed text comparisons at final SQL rendering."""
from __future__ import annotations

from sqlglot import exp, parse_one

from shared.connector_qualify import normalize_type_token
from src.execution.member_comparison import MEMBER_ANCHOR, MEMBER_KEYS_PARAMETER, active_member_input

_PROOF_NAME = "_tessallite_key_verified"


def _sqlserver_character_type(declaration: str) -> exp.DataType:
    unicode = normalize_type_token(declaration) in {"NCHAR", "NVARCHAR", "NTEXT"}
    return exp.DataType.build("NVARCHAR(MAX)" if unicode else "VARCHAR(MAX)", dialect="tsql")


def _tsql_anchor(anchor: exp.Subquery, declaration: str) -> None:
    if normalize_type_token(declaration) not in {"TEXT", "NTEXT"}:
        return
    projection, = anchor.this.selects
    converted = exp.Cast(this=projection.this, to=_sqlserver_character_type(declaration))
    projection.set("this", converted)
    if (group := anchor.this.args.get("group")) is not None:
        group.set("expressions", [converted.copy()])


def _key_bytes(value: exp.Expression, target: str) -> exp.Expression:
    if target in {"bigquery", "snowflake"}:
        # The proof compares the underlying bytes. Strip collation only from
        # this conversion so the native GROUP BY and ORDER BY keep it.
        value = exp.Anonymous(this="COLLATE", expressions=[value, exp.Literal.string("")])
    if target in {"postgres", "postgresql"}:
        return exp.Anonymous(this="CONVERT_TO", expressions=[value, exp.Literal.string("UTF8")])
    if target == "redshift":
        from shared.sqlglot_compat import redshift_text_bytes

        return redshift_text_bytes(value)
    if target == "snowflake":
        return exp.Anonymous(this="TO_BINARY", expressions=[value, exp.Literal.string("UTF-8")])
    if target == "tsql":
        # Decode the native code page before comparing with the Unicode input.
        text = exp.Cast(this=value, to=exp.DataType.build("NVARCHAR(MAX)", dialect="tsql"))
        return exp.Cast(this=text, to=exp.DataType.build("VARBINARY(MAX)", dialect="tsql"))
    # BigQuery emits BYTES and Spark emits BINARY. Both encode strings as UTF-8.
    return exp.Cast(this=value, to=exp.DataType.build("BINARY"))


def _key_proof(query: exp.Select, target: str, *, fixed_width: bool) -> None:
    """Keep native grouping and order, returning only exact identity evidence."""
    projection = query.selects[0]
    original, = projection.find(exp.Coalesce).expressions
    original, compared = original.copy(), projection.this.copy()
    both_null = exp.and_(exp.Is(this=original.copy(), expression=exp.Null()),
                        exp.Is(this=compared.copy(), expression=exp.Null()))
    if fixed_width:
        # Padding is a property of CHAR comparison, not of the returned key.
        original, compared = (exp.Trim(this=value, position="TRAILING") for value in (original, compared))
    original, compared = (_key_bytes(value, target) for value in (original, compared))
    equal_bytes = exp.EQ(this=original, expression=compared)
    if target == "tsql":
        equal_bytes = exp.and_(equal_bytes, exp.EQ(
            this=exp.Anonymous(this="DATALENGTH", expressions=[original.copy()]),
            expression=exp.Anonymous(this="DATALENGTH", expressions=[compared.copy()]),
        ))
    checked = exp.or_(both_null, equal_bytes)
    proof_name = _PROOF_NAME
    if projection.alias.casefold() == proof_name:
        proof_name += "_"
    proof = exp.Case(ifs=[exp.If(this=checked, true=exp.Literal.number(1))], default=exp.Literal.number(0))
    query.append("expressions", exp.alias_(proof, proof_name))

    outer = query.find_ancestor(exp.Select)
    key = outer.selects[0]
    # Some sources prefer output aliases in GROUP BY and ORDER BY.
    for key_ref in (outer.args["group"].expressions[0], outer.args["order"].expressions[0].this):
        key_ref.set("table", exp.to_identifier("member_keys"))
    proof = exp.Cast(this=exp.Min(this=exp.column(proof_name)), to=exp.DataType.build("text"))
    key.replace(exp.alias_(proof, key.this.copy()))


def _bigquery_input(keys) -> exp.Expression:
    # Index the array so its ordinal remains stable across source sorts.
    return exp.Unnest(
        expressions=[exp.GenerateSeries(
            start=exp.Literal.number(0), end=exp.Literal.number(len(keys) - 1),
        )],
        alias=exp.TableAlias(this=exp.to_identifier("keys"), columns=[exp.to_identifier("slot")]),
    )


def _literal_values(relation: exp.Values, keys, *, parameterized=False) -> exp.Expression:
    def value(key):
        if parameterized:
            return exp.Cast(this=exp.Placeholder(), to=exp.DataType.build("NVARCHAR(MAX)", dialect="tsql"))
        return exp.Null() if key is None else exp.Literal.string(key)

    relation.set("expressions", [
        exp.Tuple(expressions=[value(key), exp.Literal.number(index)])
        for index, key in enumerate(keys)
    ])
    return relation


def _comparison_input(relation: exp.Values, keys, target: str, connector: str) -> exp.Expression:
    if target in {"postgres", "postgresql"}:
        return parse_one(
            "SELECT value, ord - 1 AS slot "
            "FROM UNNEST(CAST($1 AS TEXT[])) WITH ORDINALITY AS input(value, ord)",
            read="postgres",
        ).subquery("keys")
    if target == "bigquery":
        value = relation.find_ancestor(exp.Select).selects[0].find(exp.Coalesce)
        value.set("expressions", [exp.Bracket(
            this=exp.Parameter(this=exp.Var(this=MEMBER_KEYS_PARAMETER)),
            expressions=[exp.column("slot", table="keys")],
        )])
        return _bigquery_input(keys)
    if target == "redshift":
        from src.rewrite.redshift_rewrites import ordinal_text_values

        return ordinal_text_values(relation, keys)
    if target == "snowflake":
        return parse_one(
            'SELECT CASE WHEN IS_NULL_VALUE("VALUE") THEN NULL ELSE CAST("VALUE" AS VARCHAR) END AS "value", '
            '"INDEX" AS "slot" FROM TABLE(FLATTEN(INPUT => PARSE_JSON(?)))',
            read="snowflake",
        ).subquery("keys")
    if target == "spark" and connector == "databricks":
        return parse_one(
            "SELECT value, slot FROM POSEXPLODE(FROM_JSON(?, 'array<string>')) AS input(slot, value)",
            read="databricks",
        ).subquery("keys")
    return _literal_values(relation, keys, parameterized=target == "tsql")


def _within(node: exp.Expression, root: exp.Expression) -> bool:
    while node is not None:
        if node is root:
            return True
        node = node.parent
    return False


def lower_member_comparison(tree: exp.Expression, target: str) -> exp.Expression:
    member_input = active_member_input()
    if member_input is None:
        return tree
    anchor = next((node for node in tree.find_all(exp.Subquery) if node.alias == MEMBER_ANCHOR), None)
    if anchor is None:
        return tree
    # Lower once, on the complete member statement. Every render inside a
    # member request reaches this boundary: a fragment rendered on its own
    # (for example to compare it with a security subquery) does not own the
    # statement and must not change it, and SQL parsed back from an earlier
    # render already carries the lowered input and its key proof.
    query = anchor.find_ancestor(exp.Select)
    statement = query if member_input.keys is None else query and query.find_ancestor(exp.Select)
    if statement is None or not _within(statement, tree):
        return tree
    if member_input.keys is not None and any(
        select.alias.casefold().startswith(_PROOF_NAME) for select in query.selects[1:]
    ):
        return tree
    if target == "tsql":
        _tsql_anchor(anchor, member_input.declaration)
    if member_input.keys is None:
        return tree
    projection = query.selects[0]
    fixed_width = isinstance(projection.this, exp.Cast)
    relation, = [
        join.this for join in query.args.get("joins", [])
        if isinstance(join.this, exp.Values) and join.this.alias == "keys"
    ]
    if target == "tsql":
        # Keep the collation of the anchored column and compare in its
        # VARCHAR/NVARCHAR family, including for non-Unicode code pages.
        compared = projection.find(exp.Coalesce)
        projection.set("this", exp.Cast(
            this=compared, to=_sqlserver_character_type(member_input.declaration),
        ))
    elif fixed_width and target == "spark":
        # Spark treats expression casts to CHAR as STRING. Pad the
        # comparison key explicitly and keep the original key behind its slot.
        compared = projection.this
        width, = compared.to.expressions
        projection.set("this", exp.Pad(
            this=compared.this, expression=width.this.copy(),
            fill_pattern=exp.Literal.string(" "), is_left=False,
        ))
    elif fixed_width and target == "redshift":
        # VARCHAR has the same trailing-space equality and admits keys wider
        # than CHAR. Widen the anchor before COALESCE resolves its result type.
        compared = projection.this.this
        compared.set("this", exp.Cast(
            this=compared.this, to=exp.DataType.build("VARCHAR(MAX)", dialect="redshift"),
        ))
        projection.set("this", compared)
    replacement = _comparison_input(relation, member_input.keys, target, member_input.connector)
    if replacement is not relation:
        relation.replace(replacement)
    _key_proof(query, target, fixed_width=fixed_width)
    return tree
