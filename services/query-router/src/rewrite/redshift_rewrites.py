"""PostgreSQL-canonical SQL -> Redshift: forms Redshift does not accept (Bug-12451).

Called only from ``dialects._render_for_dialect`` for the ``redshift`` target on
PostgreSQL-canonical trees, so every route (source, aggregate, pocket,
passthrough, raw, UDA, calc) gets the same rewrite. Each rewrite keeps the
PostgreSQL meaning; a form whose meaning Redshift cannot express is refused
with a clear message instead of being sent to fail or to answer differently.
"""
from __future__ import annotations

import json

from sqlglot import exp
from sqlglot.schema import Schema

from shared.redshift_expressions import (
    _any_of, _cast, _evaluate_once, _number, _operand, _paren, _refuse, extract_part,
    fractional_extract, width_bucket,
)
from shared.semantic.mathematical_functions import deterministic
from src.rewrite.constant_keys import place_constant_keys
from src.rewrite.quantified_arrays import quantified_array_to_chain

_ISO_PARTS_DIALECT = "redshift"


def rewrite_for_redshift(tree: exp.Expression, *, schema: Schema | None = None) -> exp.Expression:
    from shared.sqlglot_compat import rewrite_week_to_iso_week

    _refuse_unsupported(tree)
    tree = rewrite_week_to_iso_week(tree, _ISO_PARTS_DIALECT)
    tree = _name_recursive_cte_columns(tree)
    # Expose fractional EXTRACT inputs before type inference. Then visit
    # descendants before replacing their parents: SQLGlot transform is preorder
    # and deliberately prunes descendants of a replacement (Bug-12596).
    for node in reversed(list(tree.walk())):
        if isinstance(node, exp.Extract):
            replacement = fractional_extract(node)
            if node is tree:
                tree = replacement
            else:
                node.replace(replacement)
    from shared.redshift_numeric import annotate_numeric_types, numeric_type

    tree = annotate_numeric_types(tree, schema=schema)
    for division in tree.find_all(exp.Div):
        # The shared guard's 1. has zero scale on Redshift. Only integers
        # need another decimal place; adding it to a wide DECIMAL can overflow.
        numerator = division.this
        if (
            isinstance(numerator, exp.Mul)
            and isinstance(numerator.expression, exp.Literal)
            and not numerator.expression.is_string
            and numerator.expression.this == "1."
        ):
            dtype = numeric_type(numerator.this)
            if dtype is None:
                _refuse("division with an unknown numerator type",
                        "Cast the numerator to a supported numeric type explicitly.")
            if dtype.this in exp.DataType.INTEGER_TYPES:
                numerator.set("expression", exp.Literal.number("1.0"))

    tree = annotate_numeric_types(tree, schema=schema)
    for node in reversed(list(tree.walk())):
        replacement = _rewrite_node(node)
        if replacement is not node:
            if node is tree:
                tree = replacement
            else:
                node.replace(replacement)
    if any(node.name.upper() == "AGE" for node in tree.find_all(exp.Anonymous)):
        _refuse("AGE except as EXTRACT(YEAR|MONTH FROM AGE(a, b))",
                "Use DATEDIFF for a number of days, months or years.")
    return place_constant_keys(tree, _refuse)


def _text_comparison(comparison: exp.Expression) -> exp.Expression:
    """One text comparison of a lowered array with PostgreSQL's result.

    Redshift compares VARCHAR ignoring trailing blanks ('a' = 'a ' is true),
    and PostgreSQL text does not. Equality of the UTF-8 bytes (the governed
    member-comparison proof) keeps them distinct and keeps NULL unknown.
    Redshift's text order is not proven to be the source's, so ordered text
    comparisons are refused. Blank-padded CHAR follows its own PostgreSQL
    rules and is refused too."""
    from src.rewrite.member_comparison import _key_bytes

    if not isinstance(comparison, (exp.EQ, exp.NEQ)):
        _refuse("ordered text comparisons with an array",
                "Compare text with = or <>, or use a source with PostgreSQL text ordering.")
    sides = [comparison.this, comparison.expression]
    if any(isinstance(side.unnest(), exp.Null) or (
            isinstance(side.unnest(), exp.Cast) and isinstance(side.unnest().this.unnest(), exp.Null))
           for side in sides):
        return comparison  # NULL compares as unknown on both
    if any(side.type is not None and side.type.is_type("char") for side in sides):
        _refuse("array comparisons of blank-padded CHAR text",
                "Cast the CHAR value to VARCHAR or TEXT to compare it as text.")
    return type(comparison)(this=deterministic(_key_bytes(sides[0], "redshift")),
                            expression=deterministic(_key_bytes(sides[1], "redshift")))


def _refuse_unsupported(tree: exp.Expression) -> None:
    if tree.find(exp.Lateral) is not None:
        _refuse("LATERAL subqueries",
                "Rewrite the query with a join or one UNION ALL branch per value.")
    if tree.find(exp.ArrayAgg) is not None:
        _refuse("ARRAY_AGG on tables",
                "Return the individual values or use a source with native array aggregation.")


def _rewrite_node(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.WidthBucket):
        return width_bucket(node)
    if isinstance(node, exp.RegexpReplace):
        return _regexp_replace(node)
    if isinstance(node, exp.GroupConcat):
        return _string_agg_to_listagg(node)
    if isinstance(node, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
        return quantified_array_to_chain(node, refuse=_refuse, text_comparison=_text_comparison)
    if isinstance(node, exp.Avg):
        from shared.redshift_numeric import widen_avg

        return widen_avg(node)
    if isinstance(node, exp.Substring):
        return _regex_substring(node)
    if isinstance(node, exp.Extract):
        return _extract_from_age(node)
    return node


def ordinal_text_values(node: exp.Values, keys: list[str | None]) -> exp.Expression:
    """Lower a governed text payload as Redshift SUPER array rows."""
    alias = node.args["alias"]
    rows = list(zip(keys, range(len(keys)), strict=True))
    chunks = []
    for start in range(0, len(rows), 100):
        entries = rows[start:start + 100]
        packed = json.dumps(entries, ensure_ascii=False, separators=(",", ":"))
        if len(packed.encode("utf-8")) <= 65_535:
            array = exp.Anonymous(this="JSON_PARSE", expressions=[exp.Literal.string(packed)])
        else:
            # The JSON_PARSE string argument is a VARCHAR. An individually
            # valid key can require more bytes as escaped JSON.
            array = exp.Array(expressions=[
                exp.Array(expressions=[exp.Null() if key is None else exp.Literal.string(key), exp.Literal.number(slot)])
                for key, slot in entries
            ])
        chunks.append(exp.select(exp.alias_(array, "items")))
    payload = exp.union(*chunks, distinct=False, copy=False) if len(chunks) > 1 else chunks[0]
    entries = exp.Unnest(
        expressions=[exp.column("items", table="payload")],
        alias=exp.TableAlias(columns=[exp.to_identifier("entry")]),
    )

    def element(index, data_type, name):
        return exp.alias_(exp.Cast(
            this=exp.Bracket(this=exp.column("entry"), expressions=[exp.Literal.number(index)], offset=0),
            to=exp.DataType.build(data_type),
        ), name.copy())

    return (
        exp.select(element(0, "text", alias.columns[0]), element(1, "int", alias.columns[1]))
        .from_(payload.subquery("payload"))
        .join(entries, join_type="CROSS")
        .subquery(alias.this.copy())
    )


def _regex_substring(node: exp.Substring) -> exp.Expression:
    """PostgreSQL ``SUBSTRING(x FROM 'pattern')`` returns the first match, or
    NULL when there is none; Redshift's REGEXP_SUBSTR returns '' then."""
    pattern = node.args.get("start")
    if node.args.get("length") is not None or not (isinstance(pattern, exp.Literal) and pattern.is_string):
        return node
    _evaluate_once(node.this, "SUBSTRING(... FROM pattern)")
    unescaped = pattern.this.replace("\\\\", "").replace("\\(", "")
    if "(" in unescaped:
        _refuse("SUBSTRING with a capture group in the pattern",
                "Use REGEXP_SUBSTR with a pattern that matches only the wanted text.")
    # CASE WHEN (x) ~ p THEN REGEXP_SUBSTR(x, p) END
    return exp.Case(ifs=[exp.If(
        this=exp.RegexpLike(this=_paren(node.this), expression=_operand(pattern)),
        true=deterministic(exp.Anonymous(this="REGEXP_SUBSTR", expressions=[_operand(node.this), _operand(pattern)])),
    )])


def _extract_from_age(node: exp.Extract) -> exp.Expression:
    """``EXTRACT(YEAR|MONTH FROM AGE(a, b))``; Redshift has no AGE.

    AGE counts whole months, borrowing one when ``a``'s day and time of month
    is earlier than ``b``'s, and is negative when ``a`` is before ``b``."""
    age = node.expression
    if not (isinstance(age, exp.Anonymous) and age.name.upper() == "AGE" and len(age.expressions) == 2):
        return node
    part = (node.this.name or "").upper()
    if part not in ("YEAR", "MONTH"):
        _refuse(f"EXTRACT({part} FROM AGE(...))", "Use DATEDIFF for a number of days.")
    for operand in age.expressions:
        _evaluate_once(operand, "AGE")
    total = _age_total_months(*age.expressions)
    return exp.Div(this=total, expression=exp.Literal.number(12), typed=True) if part == "YEAR" else exp.Mod(
        this=total, expression=exp.Literal.number(12),
    )


def _age_total_months(a: exp.Expression, b: exp.Expression) -> exp.Expression:
    """Signed whole calendar months; shared with Snowflake's AGE lowering."""

    # The operands are read as Redshift SQL: Snowflake's lowering shares this.
    def part(unit: str, x: exp.Expression) -> exp.Extract:
        return extract_part(unit, _paren(x, "redshift"))

    def time_of_day(x: exp.Expression) -> exp.Cast:
        return _cast(_cast(_paren(x, "redshift"), "TIMESTAMP"), "TIME")

    def months(x: exp.Expression, y: exp.Expression) -> exp.Paren:
        # ((YEAR(x) - YEAR(y)) * 12 + MONTH(x) - MONTH(y)
        #  - CASE WHEN DAY(x) < DAY(y) OR (DAY(x) = DAY(y) AND TIME(x) < TIME(y)) THEN 1 ELSE 0 END)
        years = exp.Paren(this=exp.Sub(this=part("YEAR", x), expression=part("YEAR", y)))
        whole = exp.Sub(
            this=exp.Add(this=exp.Mul(this=years, expression=_number(12)), expression=part("MONTH", x)),
            expression=part("MONTH", y),
        )
        earlier = _any_of(
            exp.LT(this=part("DAY", x), expression=part("DAY", y)),
            exp.Paren(this=exp.And(
                this=exp.EQ(this=part("DAY", x), expression=part("DAY", y)),
                expression=exp.LT(this=time_of_day(x), expression=time_of_day(y)),
            )),
        )
        borrow = exp.Case(ifs=[exp.If(this=earlier, true=_number(1))], default=_number(0))
        return exp.Paren(this=exp.Sub(this=whole, expression=borrow))

    # CAST(CASE WHEN (a) >= (b) THEN months(a, b) ELSE -months(b, a) END AS INT)
    signed = exp.Case(
        ifs=[exp.If(this=exp.GTE(this=_paren(a, "redshift"), expression=_paren(b, "redshift")),
                    true=months(a, b))],
        default=exp.Neg(this=months(b, a)),
    )
    return _cast(signed, "INT")




_REGEXP_FLAGS = {"i": "i", "c": "c"}


def _regexp_replace(node: exp.RegexpReplace) -> exp.Expression:
    """PostgreSQL replaces the first match unless the flags hold ``g``; Redshift
    always replaces every match and reads a fourth argument as a position."""
    modifiers = node.args.get("modifiers")
    flags = modifiers.this if isinstance(modifiers, exp.Literal) else ""
    if modifiers is not None and not isinstance(modifiers, exp.Literal):
        _refuse("REGEXP_REPLACE flags that are not a literal", "Write the flags as a text literal.")
    if "g" not in flags:
        _refuse("replacing only the first regular-expression match",
                "Add the 'g' flag to replace every match.")
    unknown = sorted(set(flags) - {"g"} - set(_REGEXP_FLAGS))
    if unknown:
        _refuse(f"REGEXP_REPLACE flags {''.join(unknown)!r}", "Use only the g, i and c flags.")
    parameters = "".join(_REGEXP_FLAGS[f] for f in flags if f in _REGEXP_FLAGS)
    args = [node.this, node.expression, node.args.get("replacement") or exp.Literal.string("")]
    if parameters:
        args += [exp.Literal.number(1), exp.Literal.string(parameters)]
    return deterministic(exp.Anonymous(this="REGEXP_REPLACE", expressions=args))


def _string_agg_to_listagg(node: exp.GroupConcat) -> exp.Expression:
    # LISTAGG drops empty strings and compares DISTINCT values after trimming
    # trailing spaces. Without value-domain proof it cannot implement STRING_AGG.
    _refuse("PostgreSQL STRING_AGG semantics (empty strings and trailing spaces)",
            "Use a source with native STRING_AGG support.")


def _name_recursive_cte_columns(tree: exp.Expression) -> exp.Expression:
    """Redshift requires a column list on a recursive CTE; PostgreSQL takes the
    names from the anchor member. Add them from the anchor's output names."""
    for with_ in tree.find_all(exp.With):
        if not with_.args.get("recursive"):
            continue
        for cte in with_.expressions:
            alias = cte.args.get("alias")
            if alias is None or alias.columns:
                continue
            anchor = cte.this
            while isinstance(anchor, exp.SetOperation):
                anchor = anchor.this
            if not isinstance(anchor, exp.Select):
                continue
            names = [projection.alias_or_name for projection in anchor.selects]
            if not all(names):
                _refuse("a recursive CTE whose anchor has unnamed columns",
                        "Name every column of the anchor SELECT or list the CTE's columns.")
            alias.set("columns", [exp.to_identifier(name) for name in names])
    return tree
