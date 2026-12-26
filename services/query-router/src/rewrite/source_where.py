"""Source-path WHERE clause construction (Bug-5171: split out of ``source_sql``)."""
from __future__ import annotations

import sqlglot
from sqlglot import exp
from shared.connector_qualify import is_integer_type
from shared.semantic.calculated_expression import guard_query_divisions
from shared.semantic.sql_nodes import fragment, paren, render
from src.ir.logical_query import (
    BoundQuery,
    SemanticBindingError,
)
from src.parsing.sql_parser import flatten_identity_derived_table
from src.rewrite.conditions import (
    _render_where,
    is_numeric_col_type,
    value_is_numeric_literal,
)
from src.rewrite.dialects import (
    _dialect_to_connector,
    parse_one_strict,
)


def _is_plain_value(node: exp.Expression) -> bool:
    """A literal, or a number with a sign."""
    if isinstance(node, exp.Neg):
        return isinstance(node.this, exp.Literal) and not node.this.is_string
    return isinstance(node, exp.Literal)


def _with_where(sql: str, condition: exp.Expression) -> str:
    """``sql`` followed by ``WHERE <condition>``; both sides are rendered SQL."""
    return " ".join([sql, render(exp.Where(this=condition))])


def _build_where_clause(
    sql: str,
    bound_query: BoundQuery,
    *,
    dimensions_by_name: dict,
    _order_measures: list,
    field_expr_by_name: dict,
    filter_col_type_by_name: dict,
    _get_phys_expr,
    _get_col_type=None,
    _get_col_type_for_field=None,
    target_dialect: str = "postgres",
    private_filter_fields: dict[str, tuple[str, str | None]] | None = None,
) -> str:
    """Append the WHERE clause to ``sql`` (extracted from
    ``_build_source_sql``; Phase 3 internal decomposition, behaviour-identical).

    Returns the SQL string with the WHERE clause appended.
    """
    def render_filters(filters):
        # The type map carries source-native spellings, such as timestamp.
        connector = _dialect_to_connector(target_dialect)
        return _render_where(
            filters, field_expr_by_name, "postgresql", filter_col_type_by_name,
            like_target_connector=connector, source_connector=connector,
            require_bound_mandatory_fields=True, private_filter_fields=private_filter_fields,
        )

    # Bug-5538 (Codex round-2 finding 4): the raw-WHERE numeric gate resolves a
    # rewritten field's type via the qualified (table_alias.column) resolver when
    # available, so a semantic/physical bare-name collision cannot mis-type the
    # literal. When the caller does not supply one (e.g. unit harness), fall back
    # to the bare-name resolver keyed on the field node's column name — which is
    # itself collision-safe (returns None on ambiguity).
    if _get_col_type_for_field is None:
        def _get_col_type_for_field(field_node):  # type: ignore[misc]
            name = getattr(field_node, "name", None)
            if name and _get_col_type is not None:
                return _get_col_type(name)
            return None

    # WHERE clause: if the query has unresolvable predicates (OR, EXISTS,
    # subqueries), preserve the raw WHERE clause from the original SQL with
    # column name substitution.  Otherwise, reconstruct from extracted filters.
    if getattr(bound_query.logical_query, "has_unresolvable_where", False):
        from src.ir.logical_query import raw_query_statement

        raw_ast = flatten_identity_derived_table(
            raw_query_statement(bound_query.logical_query, parse=parse_one_strict),
        )
        raw_select = raw_ast if isinstance(raw_ast, exp.Select) else raw_ast.find(exp.Select)
        raw_where = raw_select.args.get("where") if raw_select else None
        if raw_where:
            _known_fields_lower = (
                {n.lower() for n in dimensions_by_name}
                | {m.name.lower() for m in bound_query.resolved_measures}
                | {m.name.lower() for m in _order_measures}
            )

            def _is_known_field(name: str) -> bool:
                # Recognise the semantic name, a name resolvable to a physical
                # expression, AND a bare physical column name. The last case
                # matters because the sqlglot transform (pre-order, left child
                # before right) rewrites the field operand (``.this``) to its
                # PHYSICAL column before the value operand is visited, so the
                # value-side check sees the physical name — e.g. semantic
                # ``year`` already rewritten to ``"dt"."d_year"`` when ``'1999'``
                # is examined. ``_get_col_type`` also resolves by physical name
                # as a fallback for the value-left / symmetric case.
                return (
                    name.lower() in _known_fields_lower
                    or _get_phys_expr(name, pg_canonical=True) is not None
                    or (_get_col_type is not None and _get_col_type(name) is not None)
                )

            def _value_literal(value: str, field_node):
                """Build the literal for a quoted value-side token, typed by
                the target FIELD's source data type.

                Bug-5462: MDX/XMLA slicer members (and other BI clients) render
                every member key as a quoted string, e.g. ``"d_year" = '1999'``.
                When the target column is INTEGER/NUMERIC, BigQuery rejects the
                INT64-vs-STRING comparison. Emit ``exp.Literal.number`` for a
                numeric-typed column so sqlglot transpiles a bare numeric
                literal (``= 1999``) for every dialect; keep the string literal
                for text/date columns (unchanged). A non-numeric value against a
                numeric column fails loud rather than silently corrupting the
                predicate.
                """
                col_type = (
                    _get_col_type_for_field(field_node)
                    if isinstance(field_node, exp.Column)
                    else None
                )
                if is_numeric_col_type(col_type):
                    if value_is_numeric_literal(value):
                        # Bug-5546: an INTEGER column rejects a fractional literal
                        # (year = 19.99) — BigQuery would silently coerce + return
                        # empty. Fractions stay valid for FLOAT/NUMERIC columns.
                        if is_integer_type(col_type) and "." in str(value):
                            raise SemanticBindingError(
                                f"Fractional value {value!r} compared to integer "
                                f"column '{getattr(field_node, 'name', '?')}' in "
                                f"WHERE clause"
                            )
                        from src.rewrite.conditions import sql_numeric_literal

                        return sql_numeric_literal(value, col_type=col_type)
                    raise SemanticBindingError(
                        f"Non-numeric value {value!r} compared to numeric "
                        f"column '{getattr(field_node, 'name', '?')}' in WHERE "
                        f"clause"
                    )
                return exp.Literal.string(value)

            # Bug-5538 (Codex findings 2 & 3): genuine ``exp.Literal`` string
            # members (e.g. ``d_year = '1999'`` / ``IN ('1999','2000')`` /
            # ``IN (SELECT '1999')``) carry their text in ``.this`` rather than
            # ``.name``; ``_value_literal`` re-types them identically.
            _value_literal_from_str = _value_literal

            def _in_subselect_field(node):
                """If ``node`` is a top-level projection literal of a SELECT that
                forms the RHS subquery of an outer ``exp.In``, return that IN's
                LHS field column; else None.

                Bug-5538 (Codex finding 3): a subselect filter form such as
                ``d_year IN (SELECT '1999')`` projects the member as a string
                literal inside the inner SELECT, so it never sits directly under
                the IN. Walk up projection -> (Alias) -> Select -> Subquery -> In
                to inherit the OUTER numeric column's type.
                """
                cur = node.parent
                # Skip an enclosing alias on the projection (SELECT '1999' AS y).
                if isinstance(cur, exp.Alias):
                    cur = cur.parent
                if not isinstance(cur, exp.Select):
                    return None
                # The literal must be a top-level projection, not buried in a
                # nested expression / WHERE of the inner select.
                if node not in cur.expressions and not any(
                    proj is node or (isinstance(proj, exp.Alias) and proj.this is node)
                    for proj in cur.expressions
                ):
                    return None
                sub = cur.parent
                if not isinstance(sub, exp.Subquery):
                    return None
                in_node = sub.parent
                if isinstance(in_node, exp.In) and isinstance(in_node.this, exp.Column) \
                        and _is_known_field(in_node.this.name):
                    return in_node.this
                return None

            def _numeric_target_field(node):
                """If ``node`` is a value-side literal (or a ``-literal``) whose
                target FIELD is a known NUMERIC column, return that field node;
                else None.

                Bug-5538 (Codex round-2 finding 2): the value-side numeric gate
                must cover EVERY RHS literal/token against a numeric column — not
                only string literals. A numeric/raw literal RHS (``d_year = 1e9``,
                ``= +1``, a dialect-parsed bare token) otherwise rendered as-is,
                bypassing ``value_is_numeric_literal``. This resolves the target
                field for the IN-member, binary-comparison and subselect shapes so
                the caller can validate the literal text the same way for both
                string and numeric literals.

                Bug-5539 (Codex round-3 findings 1 & 2): two more value-side
                shapes are resolved here so the SAME validator gates them too:
                  - ``exp.Between`` low/high bounds — the target field is the
                    BETWEEN's ``.this`` (``int_dim BETWEEN 1e9 AND 2e9`` under an
                    OR / unresolvable WHERE previously skipped validation).
                  - a sign-wrapped literal (``-1e9`` parses as ``Neg(Literal)``,
                    so the literal's parent is the ``Neg``, not the comparison) —
                    step over the ``Neg`` to find the real predicate parent so a
                    negative scientific form is validated in its full spelling.
                """
                # Step over a unary-sign wrapper: a negative literal parses as
                # Neg(Literal(...)), so the literal sits one level below the real
                # predicate node. Treat the Neg as the value node for parent
                # resolution; the caller validates the signed spelling.
                value_node = node
                if isinstance(node.parent, exp.Neg):
                    value_node = node.parent
                parent = value_node.parent
                if isinstance(parent, exp.In) and value_node is not parent.this:
                    field_node = parent.this
                    if isinstance(field_node, exp.Column) and _is_known_field(field_node.name):
                        return field_node
                    return None
                if isinstance(parent, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
                    other = parent.right if value_node is parent.left else parent.left
                    if isinstance(other, exp.Column) and _is_known_field(other.name):
                        return other
                    return None
                if isinstance(parent, exp.Between):
                    field_node = parent.this
                    if isinstance(field_node, exp.Column) and _is_known_field(field_node.name):
                        return field_node
                    return None
                return _in_subselect_field(value_node)

            def _qualify_where(node):
                # sqlglot relinks a whole list for every member it replaces, so a
                # list of plain values is rebuilt once instead.
                if (
                    isinstance(node, exp.In) and isinstance(node.this, exp.Column)
                    and node.expressions and all(map(_is_plain_value, node.expressions))
                ):
                    rebuilt = exp.In(**{
                        **node.args,
                        "this": _qualify_where(node.this),
                        "expressions": [_qualify_where(value) for value in node.expressions],
                    })
                    rebuilt.comments = node.comments
                    return rebuilt
                # Bug-5538 (Codex findings 2 & 3): re-type / validate value-side
                # literals so a numeric column gets a numeric literal in the raw
                # OR / IN / subselect shapes (Excel set & multi-member slicers,
                # subselect filters). Columns are handled below; this branch
                # covers genuine ``exp.Literal`` members that the column-only path
                # never visited.
                # Consume the sign with its literal before visiting its child.
                # The native minimum may have a larger magnitude than the
                # maximum, so casting the unsigned child first is not exact.
                negated = (
                    isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal)
                    and not node.this.is_string
                )
                literal = node.this if negated else node
                if isinstance(literal, exp.Literal):
                    field_node = _numeric_target_field(node)
                    if field_node is not None:
                        if literal.is_string:
                            # String member: re-type for numeric columns, keep the
                            # string literal for text/date columns (unchanged).
                            return _value_literal_from_str(literal.this, field_node)
                        # Codex round-2 finding 2: a non-string (numeric/raw) RHS
                        # token against a known NUMERIC column must clear the SAME
                        # strict validator. A non-conforming token (``1e9``,
                        # ``+1`` — sqlglot folds the sign, but defence-in-depth)
                        # fails loud; a conforming integer/decimal is rebuilt as a
                        # canonical numeric literal rather than passed through raw.
                        col_type = (
                            _get_col_type_for_field(field_node)
                            if isinstance(field_node, exp.Column)
                            else None
                        )
                        if is_numeric_col_type(col_type):
                            spelling = ("-" if negated else "") + literal.this
                            if value_is_numeric_literal(spelling):
                                # Genuine SQL decimals are expressions rather
                                # than quoted integer members. Keep their exact
                                # signed type through the same literal owner
                                # used by the extracted-filter path.
                                from src.rewrite.conditions import sql_numeric_literal

                                return sql_numeric_literal(spelling, col_type=col_type)
                            if not is_integer_type(col_type) and "e" in spelling.lower():
                                # This is an exp.Literal parsed from authored
                                # SQL, not a string/member value. Keep its
                                # typed SQL AST on the preserved-WHERE path;
                                # the strict member renderer above stays strict.
                                return node
                            raise SemanticBindingError(
                                f"Non-numeric value {spelling!r} compared to "
                                f"numeric column "
                                f"'{getattr(field_node, 'name', '?')}' in WHERE "
                                f"clause"
                            )
                    return node
                if isinstance(node, exp.Column):
                    phys = _get_phys_expr(node.name, pg_canonical=True)
                    if phys:
                        return sqlglot.parse_one(phys, read="postgres")
                    # Bug-457: double-quoted values (e.g. "WEB") are parsed as
                    # Column nodes but are not known fields. Only convert to a
                    # string literal when on the VALUE side of a comparison
                    # whose other child is a known semantic field. Unquoted
                    # unknown columns always raise — they are real field refs.
                    if node.name.lower() not in _known_fields_lower:
                        is_quoted = getattr(node.this, "quoted", False)
                        parent = node.parent
                        # Case 1: inside an IN expression list — the field is
                        # parent.this, values are in parent.expressions.
                        if isinstance(parent, exp.In):
                            field_node = parent.this
                            if (
                                is_quoted
                                and isinstance(field_node, exp.Column)
                                and _is_known_field(field_node.name)
                                and node is not parent.this
                            ):
                                return _value_literal(node.name, field_node)
                            raise SemanticBindingError(
                                f"Unknown column '{node.name}' in WHERE clause"
                            )
                        # Case 2: binary comparison — symmetric value-side
                        # detection: convert only quoted tokens when the
                        # OTHER side is a known field.
                        if isinstance(parent, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Is)):
                            other = parent.right if node is parent.left else parent.left
                            other_is_known = (
                                isinstance(other, exp.Column)
                                and _is_known_field(other.name)
                            )
                            if is_quoted and other_is_known:
                                return _value_literal(node.name, other)
                            raise SemanticBindingError(
                                f"Unknown column '{node.name}' in WHERE clause"
                            )
                return node
            # The caller's own predicate only: a division in it follows the
            # query's division rule. Default and security filters are composed
            # elsewhere and are not touched.
            raw_tree = guard_query_divisions(raw_where.this).transform(_qualify_where)

            def _preserve_integer_comparison_type(node):
                # Retain binding's type across the canonical SQL boundary.
                # Casts authored on decimal-only operands convey no such type.
                operands = []
                if isinstance(node, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
                    operands = [("this", node.left, [node.right]), ("expression", node.right, [node.left])]
                elif isinstance(node, exp.In):
                    operands = [("this", node.this, node.expressions or [node.args.get("query")])]
                elif isinstance(node, exp.Between):
                    operands = [("this", node.this, [node.args.get("low"), node.args.get("high")])]
                for key, field, values in operands:
                    if not isinstance(field, exp.Column) or not is_integer_type(_get_col_type_for_field(field)):
                        continue
                    if any(
                        cast.to.this == exp.DType.DECIMAL
                        for value in values if value is not None for cast in value.find_all(exp.Cast)
                    ):
                        node.set(key, exp.Cast(this=field.copy(), to=exp.DataType.build("BIGINT")))
                return node

            raw_sql = raw_tree.transform(_preserve_integer_comparison_type).sql(dialect="postgres")
            # The raw WHERE is the caller's predicate only. Persona default
            # filters were merged into resolved_filters and must still AND in.
            persona_scope = render_filters(
                [
                    f for f in (getattr(bound_query, "resolved_filters", None) or [])
                    if getattr(f, "mandatory", False)
                ]
            )
            if persona_scope:
                sql = _with_where(sql, exp.And(this=paren(fragment(raw_sql)), expression=fragment(persona_scope)))
            else:
                sql = _with_where(sql, fragment(raw_sql))
        else:
            where = render_filters(bound_query.resolved_filters)
            if where:
                sql = _with_where(sql, fragment(where))
    else:
        where = render_filters(bound_query.resolved_filters)
        if where:
            sql = _with_where(sql, fragment(where))

    return sql
