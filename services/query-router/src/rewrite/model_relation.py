"""Serve a passthrough statement over the model relation, not the fact table.

Bug-10286. A passthrough statement (complex SQL, an aggregate over a literal
such as ``SUM(1)``, a function grain) is executed as the caller wrote it. The
historical rewrite swapped the model name for the anchor (fact) table only, so
a model field that lives on a joined dimension or calendar table, or whose
name differs from its physical column, reached the source unbound and failed
there ("column does not exist").

The model relation is the flat, ungrouped relation the raw route already
builds: the anchor table plus the join plan, each field projected under its
own name. Replacing every model reference with ``(<relation>) AS <name>``
layers the caller's derivation on top of the model query (the derived-query
rule), so joins, calendar parts and renamed fields bind through the semantic
model.

Fail closed:

* a statement whose every referenced model field is an anchor column of the
  same name, with no mandatory population relation, keeps the historical
  anchor substitution unchanged (callers see byte-identical SQL for the
  shapes that already worked);
* a calculated measure is written out as its formula over the relation
  (``calculated_in_statement``);
* a period-variant or semi-additive measure has no row-level value, so a
  reference to one inside such a statement is refused rather than served with a
  meaningless per-row number;
* a physical column of a non-anchor table that is not a model field is refused
  (it is not part of the relation the statement is served over).
"""
from __future__ import annotations

from shared.security.predicate_compiler import SecurityColumnOwner

import copy
import dataclasses
from typing import Any, Sequence

import sqlglot
from sqlglot import exp

from shared.sqlglot_compat import group_uses_output_alias
from shared.schemas.measure_kinds import is_calculated, is_composite, is_semi_additive, is_time_variant
from shared.semantic.calculated_expression import guard_query_divisions
from shared.semantic.graph_order import pick_anchor_table
from shared.semantic.sql_nodes import fragment, number, render
from shared.semantic.join_population_serving import augment_required_table_ids
from src.ir.logical_query import BoundQuery, LogicalQuery, SemanticBindingError, UnsupportedSQL, raw_query_statement
from src.semantic.output_measures import (
    bound_output_measures, carry_outer_projections, project_measures, project_unchanged,
)
from src.rewrite.calculated_in_statement import (
    expand_calculated_measures, expandable, require_bound_reads,
)
from src.rewrite.dialects import is_bare_session_keyword, render_tree_for_dialect
from src.rewrite.model_scope import model_join_using_names, model_table_ids, physical_table_nodes
from src.rewrite.table_resolution import _load_model_graph


def _model_reference_names(bound_query: BoundQuery) -> set[str] | tuple[tuple[str, ...], ...]:
    admitted = getattr(bound_query.logical_query, "admitted_model_relations", None)
    if admitted is not None:
        return admitted
    slug = (getattr(getattr(bound_query, "model", None), "slug", "") or "").lower()
    names = {slug} if slug else set()
    names.update(
        alias.lower()
        for alias, target in (getattr(bound_query.logical_query, "relation_aliases", {}) or {}).items()
        if target.lower() in {slug, str(bound_query.model.id).lower()}
    )
    return names


def row_level_unsupported(measure: Any) -> str | None:
    """Why *measure* has no value per fact row, or None when it has one.

    One rule for every route that reads fact rows or a stored column in place
    of the measure's own calculation: the model relation below, the pocket
    rewrite and the derived-expression aggregate read.
    """
    if is_calculated(measure):
        return "a calculated measure"
    if is_composite(measure):
        return "a composite measure"
    if is_time_variant(measure):
        return "a period-variant measure"
    if is_semi_additive(measure):
        return "a semi-additive measure"
    return None


def refuse_measures_without_row_value(measures: Sequence[Any]) -> None:
    """Refuse a row-level read of a measure that has no value per fact row."""
    for m in measures:
        kind = row_level_unsupported(m)
        if kind == "a semi-additive measure":
            raise UnsupportedSQL(
                f"{m.name!r} is {kind}; a condition on the rows cannot use its "
                "finished value. Read the measure with GROUP BY in its own "
                "subquery, then filter or join the result."
            )
        if kind:
            raise UnsupportedSQL(
                f"{m.name!r} is {kind}; it has no per-row value and cannot be used "
                "inside a subquery or row-level expression. Select it directly "
                "from the model with GROUP BY instead. If the query does not use "
                f"{m.name!r}, remove it from the inner subquery, or rename a "
                "subquery name that a nested query reuses: a subquery in a NATURAL "
                "JOIN, or read as a whole row (q.*) under a reused name, keeps "
                "every column it lists."
            )


def _select_from(item: exp.Expression, table_sql: str) -> str:
    """``SELECT <item> FROM <table>``, the raw query text of a synthetic model read."""
    return render(exp.Select(expressions=[item], from_=exp.From(this=fragment(table_sql))))


def _field_name(row: Any) -> str:
    value = row.get("name") if isinstance(row, dict) else getattr(row, "name", None)
    return str(value or "")


def _prune_derived_projections(select: exp.Select) -> None:
    """Drop projections of *select*'s derived tables that *select* never reads.

    Conservative by construction; a derived table is pruned only when:
    * it is an aliased subquery in FROM/JOIN whose body is a plain SELECT (no
      DISTINCT, no set operation, no ``*`` in its projection);
    * the enclosing SELECT has no ``*`` in its projection and every column it
      mentions is either qualified, or the derived table is its only source;
    * the enclosing SELECT never reads the derived table's whole row (``q.*``
      or ``q`` anywhere, for example ``(q.*) IS NULL`` or ``to_json(q)``);
    * no NATURAL join it takes part in follows it: a join combines every
      input before it with its own right input, so only those can supply the
      common names it matches on.
    A projection is kept when its position is inside the alias's column alias
    list, when its output name is referenced anywhere in the enclosing SELECT
    (qualified by that alias, or unqualified), or when it is a key of a JOIN
    ... USING it takes part in. CTEs are never touched. Recurses into the
    derived tables that remain.
    """
    sources = [
        # sqlglot 30 stores FROM under "from_"; older releases used "from".
        node for node in [
            select.args.get("from_") or select.args.get("from"),
            *(select.args.get("joins") or []),
        ]
        if node is not None
    ]
    derived = [
        (position, src.this) for position, src in enumerate(sources)
        if isinstance(src.this, exp.Subquery) and src.this.alias
    ]
    if not derived:
        return
    if any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star))
           for e in select.expressions):
        return
    # Identity, not equality: sqlglot compares expressions structurally, so an
    # outer ``a`` would otherwise "belong" to a derived table that also has ``a``.
    inside = {id(node) for _, d in derived for node in d.walk()}
    # Include references from correlated subqueries in the enclosing SELECT.
    # They can read a derived output even though their nearest SELECT is not
    # this one; retaining an extra projection is safer than pruning a live read.
    own_columns = [
        c for c in select.find_all(exp.Column) if id(c) not in inside
    ]
    single_source = len(sources) == 1
    if not single_source and any(not c.table for c in own_columns):
        return
    # A whole-row read (``q.*`` or a bare ``q``) consumes every published
    # output of that derived table, so none of its projections may go.
    aliases = {sub.alias.lower() for _, sub in derived}
    whole_row = {
        (c.table if isinstance(c.this, exp.Star) else c.name).lower()
        for c in own_columns
        if isinstance(c.this, exp.Star)
        or (not c.table and c.name.lower() in aliases)
    }
    for position, sub in derived:
        body = sub.this
        # NATURAL and USING joins match on published output names that no
        # column expression mentions. Join ``i`` combines sources ``0..i``,
        # so only the joins at or after this table's position can read it.
        later_joins = sources[max(position, 1):]
        natural = any(
            str(join.args.get("method") or "").upper() == "NATURAL"
            for join in later_joins
        )
        using_keys = {
            key.name.lower()
            for join in later_joins
            for key in join.args.get("using") or []
        }
        if not isinstance(body, exp.Select) or body.args.get("distinct"):
            continue
        if any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star))
               for e in body.expressions):
            continue
        # An expression projection can change row cardinality even if the
        # outer SELECT never reads its value (for example an aggregate or a
        # set-returning function). Prune only direct column/literal projections;
        # recurse below so safe nested plain projections can still be reduced.
        def _is_simple_projection(item: exp.Expression) -> bool:
            if isinstance(item, exp.Alias):
                item = item.this
            return isinstance(
                item, (exp.Column, exp.Literal, exp.Null, exp.Boolean)
            )

        if not all(_is_simple_projection(item) for item in body.expressions):
            _prune_derived_projections(body)
            continue

        # Positional GROUP/ORDER references bind to projection positions, so
        # pruning before them could change or invalidate their meaning.
        has_positional_group_or_order = False
        for clause_name in ("group", "order"):
            clause = body.args.get(clause_name)
            for term in clause.walk() if clause is not None else ():
                if (
                    isinstance(term, exp.Literal)
                    and not term.is_string
                    and str(term.this).isdigit()
                ):
                    has_positional_group_or_order = True
                    break
            if has_positional_group_or_order:
                break
        alias = sub.alias.lower()
        if has_positional_group_or_order or natural or alias in whole_row or "" in whole_row:
            _prune_derived_projections(body)
            continue
        # A column alias list (``AS q(member)``) renames the first projections
        # by position; later ones keep their own names. The aliased prefix is
        # always kept so no position shifts; a later projection is kept when
        # its own name is read, which also keeps a duplicate of a renamed name.
        table_alias = sub.args.get("alias")
        aliased = (
            len(table_alias.columns)
            if isinstance(table_alias, exp.TableAlias) else 0
        )
        read = using_keys | {
            c.name.lower() for c in own_columns
            if (c.table or "").lower() == alias or (not c.table and single_source)
        }
        # Names the inner query itself orders or groups by must stay.
        inner_refs = {
            c.name.lower()
            for key in ("order", "group")
            for node in ([body.args.get(key)] if body.args.get(key) else [])
            for c in node.find_all(exp.Column)
        }
        kept = [
            e for position, e in enumerate(body.expressions)
            if position < aliased
            or e.alias_or_name.lower() in read
            or e.alias_or_name.lower() in inner_refs
        ]
        if kept and len(kept) < len(body.expressions):
            body.set("expressions", kept)
        _prune_derived_projections(body)


def parse_passthrough(
    raw_query: str, dialect: str, *, statement: exp.Expression | None = None,
) -> exp.Expression:
    """Parse a passthrough statement with unread derived-table columns pruned.

    Power BI DirectQuery (owner test 2026-09-30) folds a filter step as
    ``SELECT a, SUM(b) FROM (SELECT <every model column> FROM model WHERE f)``;
    the inner projection lists every calculated measure although the outer
    query reads none of them, and the calculated-measure refusal fired on
    columns that are never used. Only PostgreSQL-dialect input is pruned, with
    the conservative rules of ``_prune_derived_projections`` (sqlglot's
    ``pushdown_projections`` is unsafe on unqualified SQL: it reduced a CTE to
    ``SELECT MAX(1)``). A calculated measure the statement does read row-level
    is still refused. The ONE parse used by the check, fact-group selection,
    the receipt and the SQL that is served.
    """
    tree = sqlglot.parse_one(raw_query, read=dialect) if statement is None else statement
    if dialect != "postgres":
        return tree
    pruned = tree.copy()
    try:
        for select in [pruned] if isinstance(pruned, exp.Select) else []:
            _prune_derived_projections(select)
    except Exception:  # noqa: BLE001 - an unprunable shape keeps its projections
        return tree
    return pruned


def _row_value(row: Any, name: str) -> Any:
    return row.get(name) if isinstance(row, dict) else getattr(row, name, None)


def _bound_field_rows(bound_query: Any) -> tuple[list[Any], list[Any]]:
    """Return the dimensions and measures the binder actually resolved.

    When the binder supplies a resolved surface, only its published field
    identities can participate in the SQL rewrite.
    """
    dimensions: list[Any] = []
    seen_dimensions: set[tuple[str, str, str]] = set()
    having = (
        getattr(bound_query, "resolved_having", None)
        if getattr(getattr(bound_query, "logical_query", None), "having_raw", None)
        else None
    )
    # A field only the sort names is bound in the sort's own record.
    order = getattr(bound_query, "resolved_order", None)
    for field in [
        *(getattr(bound_query, "resolved_dimensions", None) or []),
        *((getattr(bound_query, "resolved_dimensions_by_name", None) or {}).values()),
        *(having.dimensions.values() if having is not None else ()),
        *(order.dimensions.values() if order is not None else ()),
    ]:
        key = (
            "dimension",
            str(_row_value(field, "id") or id(field)),
            _field_name(field).lower(),
        )
        if key not in seen_dimensions:
            seen_dimensions.add(key)
            dimensions.append(field)
    measures: list[Any] = []
    seen_measures: set[tuple[str, str, str]] = set()
    for field in [
        *(getattr(bound_query, "resolved_measures", None) or []),
        *(having.measures.values() if having is not None else ()),
        *(order.measures.values() if order is not None else ()),
    ]:
        key = (
            "measure",
            str(_row_value(field, "id") or id(field)),
            _field_name(field).lower(),
        )
        if key not in seen_measures:
            seen_measures.add(key)
            measures.append(field)
    return dimensions, measures


def _resolved_reference_fields(
    tree: exp.Expression, shape: Any, bound_query: Any, *,
    preserve_reference_names: bool,
) -> tuple[set[str], list[Any], list[Any]]:
    from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
    from sqlglot.optimizer.scope import traverse_scope

    bound_dims, bound_measures = _bound_field_rows(bound_query)
    exact_field_names = {
        _field_name(row)
        for row in [
            *bound_dims,
            *bound_measures,
            *(getattr(shape, "dimensions", None) or []),
            *(getattr(shape, "measures", None) or []),
        ]
        if _field_name(row)
    }

    try:
        scopes = traverse_scope(tree)
        referenced: set[str] = set()
        reference_spellings: dict[str, set[str]] = {}
        for scope in scopes:
            select = scope.expression
            aliases = {
                normalize_identifiers(item.args["alias"].copy(), dialect="postgres").name
                for item in select.expressions if isinstance(item, exp.Alias)
            } if isinstance(select, exp.Select) else set()
            order = select.args.get("order") if isinstance(select, exp.Select) else None
            group = select.args.get("group") if isinstance(select, exp.Select) else None
            sources = {
                alias.lower(): source
                for alias, (_node, source) in scope.selected_sources.items()
            }
            for identifier in model_join_using_names(scope):
                name = identifier.name.lower()
                spelling = identifier.name if identifier.args.get("quoted") else name
                referenced.add(name)
                reference_spellings.setdefault(name, set()).add(spelling)
            having = select.args.get("having") if isinstance(select, exp.Select) else None
            # SQLGlot's scope inventory can omit inputs under HAVING aggregates.
            having_columns = having.find_all(exp.Column) if having is not None else ()
            for column in [*scope.columns, *having_columns]:
                input_dialect = getattr(bound_query.logical_query, "input_dialect", "postgres") or "postgres"
                if input_dialect in {"postgres", "postgresql"} and is_bare_session_keyword(column, include_system_user=False):
                    continue
                if not column.name:
                    continue
                owner = column.find_ancestor(exp.Select)
                if owner is not scope.expression:
                    # SQLGlot exposes nested columns on parent scopes too;
                    # each read belongs to its nearest SELECT only.
                    continue
                normalized_col = normalize_identifiers(column.copy(), dialect="postgres").name
                if (not column.table and order is not None
                        and any(item.this.unnest() is column for item in order.expressions)
                        and normalized_col in aliases):
                    continue
                if group_uses_output_alias(column, normalized_col, group, aliases, exact_field_names):
                    continue
                if column.table:
                    source = sources.get(column.table.lower())
                    outer_scope = scope.parent
                    while source is None and outer_scope is not None:
                        outer_source = outer_scope.selected_sources.get(column.table)
                        if outer_source is not None:
                            source = outer_source[1]
                        outer_scope = outer_scope.parent
                    # A qualified output of a CTE/derived scope is local to
                    # that scope, including a correlated reference to it.
                    # An unresolved qualifier stays conservative.
                    if source is not None and not isinstance(source, exp.Table):
                        continue
                elif sources and not any(
                    isinstance(source, exp.Table) for source in sources.values()
                ):
                    # If a derived input publishes this name, it is that
                    # input's output. Otherwise it may be a correlated read
                    # from a physical outer scope, so keep it conservative.
                    if any(
                        column.name.lower() in {
                            name.lower() for name in (
                                source.outer_columns or source.expression.named_selects
                            )
                        }
                        for source in sources.values()
                        if hasattr(source, "expression")
                    ):
                        continue
                referenced.add(column.name.lower())
                spelling = column.name if column.this.args.get("quoted") else column.name.lower()
                reference_spellings.setdefault(column.name.lower(), set()).add(spelling)
    except Exception as exc:
        raise SemanticBindingError(
            "Cannot safely identify the physical field reads in this statement."
        ) from exc
    ref_dims, ref_meas = model_fields_for_reads(
        referenced, shape, bound_query,
        preserve_reference_names=preserve_reference_names,
        reference_spellings=reference_spellings,
    )
    return referenced, ref_dims, ref_meas


def model_fields_for_reads(
    referenced: set[str] | frozenset[str], shape: Any, bound_query: Any, *,
    preserve_reference_names: bool = False,
    reference_spellings: dict[str, set[str]] | None = None,
) -> tuple[list[Any], list[Any]]:
    """Resolve already-validated reads through the model relation's field mapping."""
    reference_spellings = reference_spellings or {name: {name} for name in referenced}
    bound_dims, bound_measures = _bound_field_rows(bound_query)

    logical_query = getattr(bound_query, "logical_query", None)
    if getattr(logical_query, "has_complex_sql", False):
        # Explicit reads and star outputs share the prepared namespace, but
        # curation-hidden fields are absent from the star. Use the binder's
        # approved names for explicit reads even when the star was narrowed.
        seen = {
            (
                kind,
                str(_row_value(field, "id") or id(field)),
                _field_name(field).lower(),
            )
            for kind, fields in (
                ("dimension", bound_dims), ("measure", bound_measures),
            )
            for field in fields
        }
        for kind, fields in (
            ("dimension", (getattr(bound_query, "resolved_filter_dimensions_by_name", None) or {}).values()),
            ("measure", (getattr(bound_query, "resolved_measures_by_name", None) or {}).values()),
        ):
            target = bound_dims if kind == "dimension" else bound_measures
            for field in fields:
                key = (
                    kind,
                    str(_row_value(field, "id") or id(field)),
                    _field_name(field).lower(),
                )
                if key not in seen:
                    seen.add(key)
                    target.append(field)

    bound_fields = [*(('dimension', row) for row in bound_dims),
                    *(('measure', row) for row in bound_measures)]

    # Complex SQL has no per-name resolved lists by design. The binder's
    # existing complex-query containment owner validates its physical reads.
    # Preserve the established deployed-shape mapping only when the binder did
    # not mark its result as a narrowed star. A narrowed result with no field
    # identity cannot safely be reconstructed from the full shape.
    if not bound_fields:
        if getattr(bound_query, "persona_narrowed_star", False):
            raise SemanticBindingError(
                "Cannot safely resolve model fields from a narrowed query without "
                "their bound identities."
            )
        if getattr(logical_query, "has_complex_sql", False):
            return [], []
        dims = {_field_name(d).lower(): d for d in (getattr(shape, "dimensions", None) or [])}
        meas = {_field_name(m).lower(): m for m in (getattr(shape, "measures", None) or [])}
        ref_dims = [dims[n] for n in sorted(referenced) if n in dims]
        ref_meas = [meas[n] for n in sorted(referenced) if n in meas and n not in dims]
        return ref_dims, ref_meas

    selected: dict[tuple[str, str, str], Any] = {}
    for reference_name in sorted(referenced):
        candidates = {
            (kind, str(_row_value(field, "id") or id(field))): field
            for kind, field in bound_fields
            if _field_name(field).lower() == reference_name
        }
        if any(kind == "dimension" for kind, _ in candidates):
            # A dimension and measure may share a name but have different IDs.
            # The binder resolves that spelling as the dimension in WHERE.
            candidates = {
                key: value for key, value in candidates.items()
                if key[0] == "dimension"
            }
        if len(candidates) > 1 and len({identity for _kind, identity in candidates}) == 1:
            # Bug-10853: one model object bound twice, as a plain column and
            # as a measure (a measure banded in an expression and totalled in
            # the same statement), is one identity, not an ambiguity. A name
            # that is both is a dimension.
            key = next(
                (item for item in candidates if item[0] == "dimension"),
                next(iter(candidates)),
            )
            candidates = {key: candidates[key]}
        if len(candidates) > 1:
            raise SemanticBindingError(
                f"Cannot safely preserve the bound identity of column {reference_name!r}."
            )
        if not candidates:
            continue
        (kind, identity), field = next(iter(candidates.items()))
        canonical_name = _field_name(field)
        projected_names = sorted(reference_spellings[reference_name]) if preserve_reference_names else [canonical_name]
        for projected_name in projected_names:
            projected_field = field
            if projected_name and projected_name != canonical_name:
                projected_field = copy.copy(field)
                setattr(projected_field, "name", projected_name)
            selected[(kind, identity, projected_name)] = projected_field

    ref_dims = [row for (kind, _identity, _name), row in selected.items()
                if kind == "dimension"]
    ref_meas = [row for (kind, _identity, _name), row in selected.items()
                if kind == "measure"]
    return ref_dims, ref_meas


def referenced_model_fields(
    tree: exp.Expression, shape: Any, bound_query: Any, *,
    preserve_reference_names: bool = False,
) -> tuple[set[str], list[Any], list[Any]]:
    """The model fields a complex statement reads, as the model relation projects them.

    Returns the lower-cased column names the statement mentions, and the bound
    dimension and measure rows among them (a name that is both is a dimension).
    Names the statement defines itself (CTE columns, aliases such as ``rn``) are
    not model fields and are not returned. Bug-10328: fact-group selection and
    the receipt use this same bound mapping, so they check the source reads
    without resolving a second identity from the full shape.
    """
    return _resolved_reference_fields(
        tree, shape, bound_query,
        preserve_reference_names=preserve_reference_names,
    )


def _is_projection_star(node: exp.Expression) -> bool:
    return isinstance(node, exp.Star) or (
        isinstance(node, exp.Column) and isinstance(node.this, exp.Star)
    )


def _model_projection_star_ids(
    tree: exp.Expression, model_ids: set[int], *, fail_closed: bool,
) -> set[int]:
    """Return projection-star node ids that include a direct model source.

    A function argument such as ``COUNT(*)`` is not a projection star. Source
    aliases come from SQLGlot scopes so a same-named CTE or a star over another
    joined source cannot be mistaken for the model.
    """
    if not any(_is_projection_star(p) for s in tree.find_all(exp.Select) for p in s.expressions):
        return set()
    from sqlglot.optimizer.scope import traverse_scope

    try:
        scopes = traverse_scope(tree)
    except Exception as exc:
        if fail_closed:
            raise SemanticBindingError(
                "Cannot safely resolve a projection star over the model."
            ) from exc
        return set()

    stars: set[int] = set()
    for scope in scopes:
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        selected_sources = scope.selected_sources
        model_aliases = {
            alias.lower()
            for alias, (_node, source) in selected_sources.items()
            if isinstance(source, exp.Table) and id(source) in model_ids
        }
        if not model_aliases:
            continue
        direct_aliases = {
            alias.lower()
            for alias, (_node, source) in selected_sources.items()
            if isinstance(source, exp.Table)
        }
        for projection in select.expressions:
            if isinstance(projection, exp.Star):
                if direct_aliases and direct_aliases <= model_aliases:
                    stars.add(id(projection))
                elif fail_closed:
                    raise SemanticBindingError(
                        "Cannot safely expand an unqualified star that mixes the "
                        "model with another source. Qualify the model star."
                    )
            elif isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
                if (projection.table or "").lower() in model_aliases:
                    stars.add(id(projection))
    return stars


def has_nested_model_projection_star(
    raw_query: str, match_names: set[str] | tuple[tuple[str, ...], ...], input_dialect: str = "postgres",
    *, mixed_only: bool = True, statement: exp.Expression | None = None,
) -> bool:
    """Whether a nested SELECT projects a star from a bound model table."""
    try:
        tree = parse_passthrough(raw_query, input_dialect, statement=statement)
    except Exception as exc:
        raise SemanticBindingError(
            "Cannot safely classify a nested model projection star."
        ) from exc
    model_ids = model_table_ids(tree, match_names)
    if not model_ids:
        return False
    stars = _model_projection_star_ids(tree, model_ids, fail_closed=True)
    if not stars:
        return False
    return any(
        id(projection) in stars
        and (not mixed_only or len(select.expressions) > 1)
        and (select.find_ancestor(exp.Subquery) is not None
             or select.find_ancestor(exp.CTE) is not None)
        for select in tree.find_all(exp.Select)
        for projection in select.expressions
    )


def _merge_field_rows(existing: list[Any], additions: list[Any]) -> list[Any]:
    """Append bound model fields without duplicating a projected field."""
    # These are quoted projection aliases: Region and REGION are distinct.
    names = {_field_name(row) for row in existing}
    merged = list(existing)
    for row in additions:
        name = _field_name(row)
        if name and name not in names:
            names.add(name)
            merged.append(row)
    return merged


def complex_statement_fields(bound_query: Any) -> tuple[list[Any], list[Any]] | None:
    """``(dimensions, measures)`` read by a complex-SQL statement, else ``None``."""
    lq = getattr(bound_query, "logical_query", None)
    shape = getattr(bound_query, "deployed_shape", None)
    if lq is None or shape is None or not getattr(lq, "has_complex_sql", False):
        return None
    try:
        tree = parse_passthrough(
            lq.raw_query, getattr(lq, "input_dialect", None) or "postgres",
            statement=raw_query_statement(lq),
        )
    except Exception:
        return None
    match_names = _model_reference_names(bound_query)
    try:
        model_ids = model_table_ids(tree, match_names)
        stars = _model_projection_star_ids(tree, model_ids, fail_closed=False)
    except Exception:
        stars = set()
    _referenced, ref_dims, ref_meas = referenced_model_fields(
        tree, shape, bound_query,
    )
    if stars:
        ref_dims = _merge_field_rows(
            ref_dims, list(getattr(bound_query, "resolved_dimensions", None) or []),
        )
        ref_meas = _merge_field_rows(
            ref_meas, list(getattr(bound_query, "resolved_measures", None) or []),
        )
    return ref_dims, ref_meas


async def complete_model_read(
    bound_query: BoundQuery, db: Any, inner: exp.Select, inner_query: LogicalQuery, *,
    written_aggregates: dict[str, exp.Expression] | None = None, security_column_owners=None,
    allow_fanout: bool = False, source_tables: dict[Any, Any] | None = None,
) -> tuple[BoundQuery, exp.Expression]:
    """Bind one flat model query of the statement over the caller's own surface
    and return it with its finished PostgreSQL form."""
    from src.semantic.binder import bind_query_to_model
    from src.rewrite.source_sql import rewrite_for_source

    logical = bound_query.logical_query
    inner_query.composed_fact_group_id = logical.composed_fact_group_id
    inner_query.requested_fact_group_hint = logical.requested_fact_group_hint
    inner_bound = await bind_query_to_model(
        inner_query, db, include_hidden=True, binding_surface=bound_query.binding_surface,
    )
    references = []
    if inner_bound.resolved_measures or inner_bound.resolved_dimensions:
        _reads, reference_dimensions, reference_measures = referenced_model_fields(
            inner, inner_bound.deployed_shape, inner_bound, preserve_reference_names=True,
        )
        references = reference_dimensions + reference_measures

    def preserve_names(rows):
        preserved = {}
        for row in rows:
            aliases = [
                reference.name for reference in references
                if getattr(row, "id", None) is not None
                and getattr(reference, "id", None) == row.id
            ] or [row.name]
            for name in aliases:
                projected = copy.copy(row)
                projected.name = name
                preserved[(getattr(row, "id", None), name)] = projected
        return list(preserved.values())

    measures = preserve_names(inner_bound.resolved_measures)
    dimensions = preserve_names(inner_bound.resolved_dimensions)
    dimensions_by_name = dict(inner_bound.resolved_dimensions_by_name)
    dimensions_by_name.update({dimension.name: dimension for dimension in dimensions})
    inner_bound = dataclasses.replace(
        inner_bound,
        resolved_measures=measures,
        resolved_dimensions=dimensions,
        resolved_dimensions_by_name=dimensions_by_name,
        resolved_filters=inner_bound.resolved_filters + [
            predicate for predicate in bound_query.resolved_filters
            if predicate.mandatory and predicate not in inner_bound.resolved_filters
        ],
        persona_date_surface=bound_query.persona_date_surface,
        persona_dimension_surface=bound_query.persona_dimension_surface,
        requested_freshness=bound_query.requested_freshness,
        workload_principal=bound_query.workload_principal,
        workload_caller=bound_query.workload_caller,
        source_evidence=bound_query.source_evidence,
        written_aggregates=dict(written_aggregates or {}),
    )
    completed_sql = await rewrite_for_source(
        inner_bound, db, target_dialect="postgres",
        security_column_owners=security_column_owners, allow_fanout=allow_fanout,
        source_tables=source_tables,
    )
    return inner_bound, sqlglot.parse_one(completed_sql, read="postgres")


async def substitute_completed_relation(
    bound_query: BoundQuery,
    db: Any,
    *,
    target_dialect: str,
    security_column_owners=None,
    allow_fanout: bool = False,
    source_tables: dict[Any, Any] | None = None,
) -> str:
    """Keep a structural derivation above its already-scoped completed model query."""
    if db is None or bound_query.deployed_shape is None or bound_query.binding_surface is None:
        raise SemanticBindingError("A completed model derivation requires its pinned binding context.")
    logical = bound_query.logical_query
    dialect = logical.input_dialect or "postgres"
    from src.rewrite.model_scope import completed_model_derivation

    proved = completed_model_derivation(logical, bound_query.model)
    if proved is None:
        from src.rewrite.comparison_in_statement import substitute_completed_leaves

        return await substitute_completed_leaves(
            bound_query, db, target_dialect=target_dialect,
            security_column_owners=security_column_owners, allow_fanout=allow_fanout,
            source_tables=source_tables,
        )
    tree, inner, inner_query = proved
    inner_bound, completed = await complete_model_read(
        bound_query, db, inner, inner_query, security_column_owners=security_column_owners,
        allow_fanout=allow_fanout, source_tables=source_tables,
    )
    bound_query.source_evidence.output_measures = carry_outer_projections(
        tree, inner, bound_output_measures(inner_bound), dialect=dialect, completed=completed,
    )
    bound_query.source_evidence.output_dimensions = carry_outer_projections(
        tree, inner,
        project_unchanged(inner, {name: name for name in inner_bound.dim_type_by_name}, dialect=dialect),
        dialect=dialect, completed=completed,
    )
    inner.replace(completed)
    return render_tree_for_dialect(guard_query_divisions(tree), target_dialect, pg_canonical=dialect == "postgres")


async def substitute_model_relation(
    bound_query: BoundQuery,
    db: Any,
    *,
    target_dialect: str,
    source_tables: dict[Any, Any] | None = None,
    security_column_owners: Sequence[SecurityColumnOwner] | None = None,
    force_relation: bool = False,
) -> str | None:
    """Return the statement served over the model relation, or ``None``.

    ``None`` means the historical anchor-table substitution serves the
    statement correctly (or there is no deployed shape / model reference to
    work with) and the caller should use it. ``force_relation`` keeps the
    structural layer when the caller cannot use the anchor substitution.
    """
    shape = getattr(bound_query, "deployed_shape", None)
    if shape is None or db is None:
        return None
    lq = bound_query.logical_query
    input_dialect = getattr(lq, "input_dialect", None) or "postgres"
    match_names = _model_reference_names(bound_query)
    display_name = (getattr(bound_query.model, "display_name", None) or "").lower()
    slug = (getattr(bound_query.model, "slug", None) or "").lower()
    display_is_referenced = bool(
        display_name and display_name != slug
        and any((name or "").lower() == display_name
                for name in (getattr(lq, "from_tables", None) or []))
    )
    try:
        # The caller's own statement, before the model's relation is put in:
        # every division in it follows the query's division rule.
        tree = guard_query_divisions(parse_passthrough(
            lq.raw_query, input_dialect, statement=raw_query_statement(lq),
        ))
    except Exception as exc:
        if display_is_referenced:
            raise SemanticBindingError(
                "Cannot safely resolve the model display-name source reference."
            ) from exc
        if getattr(lq, "select_star", False):
            raise SemanticBindingError(
                "Cannot safely parse a model star over its bound projection."
            ) from exc
        return None

    model_ids = model_table_ids(tree, match_names)
    if display_is_referenced:
        display_ids = {
            id(table) for table in physical_table_nodes(tree)
            if table.name.lower() == display_name
        }
        if display_ids - model_ids:
            raise SemanticBindingError(
                "Use the model slug in a passthrough FROM clause; its display name "
                "cannot be safely substituted as a source table."
            )
    if not model_ids:
        return None
    if (source_tables is not None or security_column_owners) and any(
        id(table) not in model_ids for table in physical_table_nodes(tree)
    ):
        raise SemanticBindingError("Cannot trace a source identity for an unbound table reference.")
    model_stars = _model_projection_star_ids(tree, model_ids, fail_closed=True)

    referenced, ref_dims, ref_meas = referenced_model_fields(
        tree, shape, bound_query, preserve_reference_names=True,
    )
    explicit_ref_meas = list(ref_meas)
    star_dims: list[Any] = []
    star_meas: list[Any] = []
    if model_stars:
        # The binder's ordinary star expansion is already filtered to the
        # caller's visible model. Keep its object identities as the authority
        # for implicit star fields; a name found only in the deployed shape is
        # not made visible by this rewrite.
        star_dims = list(getattr(bound_query, "resolved_dimensions", None) or [])
        star_meas = list(getattr(bound_query, "resolved_measures", None) or [])
        if not star_dims and not star_meas:
            raise SemanticBindingError(
                "Cannot safely expand a model star without its bound projection."
            )
        ref_dims = _merge_field_rows(ref_dims, star_dims)
        ref_meas = _merge_field_rows(ref_meas, star_meas)

    def record_output_projections() -> None:
        if not lq.has_complex_sql or len(model_ids) != 1:
            return
        model_read = next(table for table in tree.find_all(exp.Table) if id(table) in model_ids)
        leaf = model_read.parent
        if isinstance(leaf, exp.From) and isinstance(leaf.parent, exp.Select):
            inner = leaf.parent
            canonical_names = {
                str(measure.id): measure.name
                for measure in bound_query.resolved_measures_by_name.values()
                if getattr(measure, "id", None) is not None
            }
            dimension_names = {dimension.name for dimension in ref_dims}
            measures = {
                measure.name: measure for measure in ref_meas if measure.name not in dimension_names
            }
            outputs = project_measures(inner, measures, dialect=input_dialect)
            bound_query.source_evidence.output_measures = carry_outer_projections(
                tree, inner, None if outputs is None else {
                    label: dataclasses.replace(
                        metadata, measure_name=canonical_names.get(metadata.measure_id, metadata.measure_name),
                    )
                    for label, metadata in outputs.items()
                },
                dialect=input_dialect,
            )
            dimensions = {name: name for name in bound_query.dim_type_by_name}
            bound_query.source_evidence.output_dimensions = carry_outer_projections(
                tree, inner, project_unchanged(inner, dimensions, dialect=input_dialect),
                dialect=input_dialect,
            )

    if not model_stars:
        record_output_projections()

    tables_by_id, _joins, columns_by_id, _udas = await _load_model_graph(
        bound_query, db, set(),
    )
    if not tables_by_id:
        return None
    anchor = pick_anchor_table(list(tables_by_id.values()))
    population_tables = augment_required_table_ids(
        {anchor.id}, _joins, table_ids=tables_by_id,
    )
    if population_tables is None:
        raise SemanticBindingError(
            "Cannot resolve the model's mandatory population joins."
        )

    def _anchor_column_of(field: Any) -> Any | None:
        if getattr(field, "calc_expression", None) or getattr(
            field, "user_defined_attribute_id", None
        ):
            return None
        col = columns_by_id.get(getattr(field, "source_column_id", None))
        if col is None or col.model_table_id != anchor.id:
            return None
        return col


    def _anchor_served(field: Any) -> bool:
        col = _anchor_column_of(field)
        return col is not None and col.column_name == field.name

    if (not force_relation and population_tables == {anchor.id}
            and not security_column_owners
            and not any(getattr(f, "mandatory", False) for f in bound_query.resolved_filters)
            and not getattr(lq, "drill_detail_rows", False) and not model_stars
            # A written semantic qualifier must stay attached to the governed
            # model reference until its field references are rehomed.
            and not (
                any(len(parts) > 1 for parts in getattr(lq, "admitted_model_relations", ()) or ())
                and any(column.table for column in tree.find_all(exp.Column))
            )
            and all(_anchor_served(f) for f in ref_dims + ref_meas)):
        return None

    if (input_dialect == "postgres" and any(expandable(measure) for measure in explicit_ref_meas)):
        # A calculated measure is written out as its formula, so the caller's
        # functions run over it; the relation projects the formula's inputs.
        from src.rewrite.source_select_pieces import _record_consumed_default
        from src.semantic.snapshot_resolver import resolve_calculated_measure_inputs

        _parsed, inputs = await resolve_calculated_measure_inputs(
            bound_query.model, db, [m for m in explicit_ref_meas if expandable(m)],
            deployed_shape=shape,
        )
        require_bound_reads(
            tree, model_ids, referenced, {f.name.lower() for f in ref_dims + ref_meas}, model_stars,
        )
        operands, defaults = expand_calculated_measures(tree, model_ids, explicit_ref_meas, inputs)
        for measure in defaults:
            _record_consumed_default(bound_query, measure)
        starred = {id(measure) for measure in star_meas}
        explicit_ref_meas = [m for m in explicit_ref_meas if not expandable(m)]
        ref_meas = [m for m in ref_meas if not expandable(m) or id(m) in starred]
        ref_meas = _merge_field_rows(ref_meas, operands)

    # Explicit named fields retain the existing row-level refusal. Measures
    # included only through the already-bound model star use raw_sql's normal
    # implicit-star behavior (including its typed-NULL calculated fields).
    # Pruning keeps every column of a derived table in a NATURAL join or read
    # as a whole row under a name a nested query reuses (owner decision #216),
    # so an unread measure there also lands here; the message says how to
    # rewrite those shapes. UnsupportedSQL is the typed unsupported-shape
    # refusal: the API answers it as feature_not_supported (SQLSTATE 0A000),
    # which clients translate, and keeps this text as the detail message.
    # A semi-additive measure of a source column has a value on each row. Its
    # name means something else only alone in a grouped SELECT, or in a row
    # condition, so only those reads are refused.
    from src.rewrite.comparison_in_statement import balances_without_row_value, is_closing_balance

    balances = {m.name.casefold() for m in explicit_ref_meas if is_closing_balance(m)}
    balances -= balances_without_row_value(tree, model_ids, balances)
    refuse_measures_without_row_value(
        [m for m in explicit_ref_meas if m.name.casefold() not in balances]
    )

    field_names = {
        _field_name(row).lower()
        for row in [*(getattr(shape, "dimensions", None) or []),
                    *(getattr(shape, "measures", None) or []), *ref_dims, *ref_meas]
    }
    anchor_physical = {
        c.column_name.lower(): c for c in columns_by_id.values()
        if c.model_table_id == anchor.id
    }
    other_physical = {
        c.column_name.lower() for c in columns_by_id.values()
        if c.model_table_id != anchor.id
    }
    extra_anchor = sorted(
        n for n in referenced if n not in field_names and n in anchor_physical
    )
    stray = sorted(
        n for n in referenced
        if n not in field_names and n not in anchor_physical and n in other_physical
    )
    if stray:
        raise SemanticBindingError(
            f"Column(s) {', '.join(stray)} are not fields of model "
            f"{getattr(bound_query.model, 'slug', '')!r}. Reference the model's "
            "dimensions and measures by name."
        )

    relation_lq = LogicalQuery(
        model_id=lq.model_id,
        protocol=lq.protocol,
        raw_query=_select_from(exp.Star(), str(getattr(bound_query.model, "slug", "model"))),
        requested_measures=[m.name for m in ref_meas],
        requested_dimensions=[d.name for d in ref_dims],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint=f"{lq.query_fingerprint}:model_relation",
        drill_detail_rows=getattr(lq, "drill_detail_rows", False),
        drill_join_path_ids=list(getattr(lq, "drill_join_path_ids", []) or []),
        from_tables=[getattr(bound_query.model, "slug", "model")],
        composed_fact_group_id=getattr(lq, "composed_fact_group_id", None),
    )
    relation_bq = dataclasses.replace(
        bound_query,
        logical_query=relation_lq,
        resolved_measures=ref_meas,
        resolved_dimensions=ref_dims,
        resolved_filters=[f for f in bound_query.resolved_filters if getattr(f, "mandatory", False)],
        resolved_measure_filters=[],
        resolved_dimensions_by_name={
            **getattr(bound_query, "resolved_dimensions_by_name", {}),
            **{d.name: d for d in ref_dims},
        },
        has_passthrough_expressions=False,
    )
    # Imported here: raw_sql imports this package's siblings at module load.
    from src.rewrite.raw_sql import RawRouteUnsupported, rewrite_for_raw

    if ref_dims or ref_meas or relation_bq.resolved_filters:
        try:
            relation_sql = await rewrite_for_raw(
                relation_bq, db, target_dialect="postgres", source_tables=source_tables,
                security_column_owners=security_column_owners,
            )
        except RawRouteUnsupported as exc:
            raise SemanticBindingError(
                "Cannot prove the governed source model relation."
            ) from exc
    else:
        # A fieldless COUNT/constant still needs the model's row population.
        # Reuse the existing no-column source owner for its joined SELECT 1.
        from shared.connector_qualify import quote_identifier
        from src.rewrite.source_sql import _build_no_columns_sql

        model_slug = getattr(bound_query.model, "slug", "model")
        relation_lq.raw_query = _select_from(number(1), quote_identifier("postgresql", model_slug))
        relation_lq.raw_query_is_sql = True
        relation_lq.from_tables = [model_slug]
        relation_sql = await _build_no_columns_sql(
            relation_bq, db, "postgres", source_tables=source_tables,
            security_column_owners=security_column_owners,
        )
    relation = sqlglot.parse_one(relation_sql, read="postgres")

    if extra_anchor:
        from shared.connector_qualify import registered_relation

        # The relation names each table by its full registered name; two
        # tables of one name in different schemas are different tables.
        anchor_parts = tuple(part.name for part in registered_relation(anchor.physical_name).parts)
        anchor_alias = None
        for t in relation.find_all(exp.Table):
            if tuple(part.name for part in t.parts) == anchor_parts:
                anchor_alias = t.alias_or_name
                break
        if anchor_alias is None:
            raise SemanticBindingError(
                "Cannot serve this statement over the model relation: the anchor "
                "table is not in the relation's join plan."
            )
        for name in extra_anchor:
            relation = relation.select(
                exp.alias_(
                    exp.column(anchor_physical[name].column_name, table=anchor_alias, quoted=True),
                    anchor_physical[name].column_name,
                    quoted=True,
                ),
                copy=False,
            )

    if model_stars:
        from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
        from sqlglot.optimizer.qualify import qualify
        from sqlglot.schema import MappingSchema

        visible_names = [
            _field_name(row) for row in [*star_dims, *star_meas]
            if _field_name(row)
        ]
        schema_names = list(dict.fromkeys([
            *visible_names,
            *(_field_name(row) for row in [*ref_dims, *ref_meas]
              if _field_name(row)),
            *(anchor_physical[name].column_name for name in extra_anchor),
        ]))
        schema_columns = {name: "TEXT" for name in schema_names}
        schema_columns.update({name.lower(): "TEXT" for name in schema_names})
        model_tables = [
            table for table in physical_table_nodes(tree) if id(table) in model_ids
        ]
        depth = max(len(table.parts) for table in model_tables)
        schema: dict = {}
        visible: dict = {}
        for table in model_tables:
            # MappingSchema uses one depth. Pad only missing qualifiers during
            # qualification, then replace these exact nodes with the model
            # relation. Keeping the written qualifiers preserves CTE scope.
            for part in ("db", "catalog")[:depth - 1]:
                if table.args.get(part) is None:
                    table.set(part, exp.to_identifier("", quoted=True))
            normalized = normalize_identifiers(table.copy(), dialect="postgres")
            schema_level, visible_level = schema, visible
            for part in normalized.parts[:-1]:
                schema_level = schema_level.setdefault(part.name, {})
                visible_level = visible_level.setdefault(part.name, {})
            schema_level[normalized.name] = schema_columns
            visible_level[normalized.name] = set(visible_names)
            table.meta["bound_model_relation"] = True
        mapping_schema = MappingSchema(
            schema=schema, visible=visible, dialect="postgres", normalize=False,
        )
        try:
            # Qualify only the SELECT scopes whose projection stars resolve
            # directly against the governed model relation. Qualifying the
            # whole statement also rewrites an outer ``SELECT * FROM (...)``
            # into name-based references; repeated joined columns then bind
            # to the first duplicate instead of preserving their ordinal
            # values. Keeping that outer star intact retains SQL's positional
            # projection semantics.
            model_star_selects = [
                select
                for select in tree.find_all(exp.Select)
                if any(id(projection) in model_stars for projection in select.expressions)
            ]
            for select in reversed(model_star_selects):
                qualified_select = qualify(
                    select,
                    schema=mapping_schema,
                    dialect="postgres",
                    validate_qualify_columns=True,
                    quote_identifiers=True,
                )
                if select.parent is None:
                    tree = qualified_select
                else:
                    select.replace(qualified_select)
        except Exception as exc:
            raise SemanticBindingError(
                "Cannot safely expand the model star over the bound projection."
            ) from exc
        # qualify() returns a transformed tree, so source ids must be rebuilt
        # before the model table is replaced by the governed relation.
        model_ids = {
            id(table) for table in tree.find_all(exp.Table) if table.meta.get("bound_model_relation")
        }
        if len(model_ids) != len(model_tables):
            raise SemanticBindingError(
                "Cannot safely locate the model source after star expansion."
            )

        record_output_projections()

    if input_dialect == "postgres":
        # Bug-10536: raw_sql publishes the bound names as quoted outputs. Quote
        # only references to those model sources, in their own SQL scopes; a CTE
        # or derived relation may publish a different same-named local column.
        from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
        from sqlglot.optimizer.scope import traverse_scope

        # Scope keys must use PostgreSQL identifier identity: bare names fold to
        # lower case, while quoted "A" and "a" identify different relations.
        tree = normalize_identifiers(tree, dialect="postgres")
        exact_outputs = set(relation.named_selects)
        output_names = {name.lower(): name for name in relation.named_selects}
        for scope in traverse_scope(tree):
            select = scope.expression
            aliases = {
                normalize_identifiers(item.args["alias"].copy(), dialect="postgres").name
                for item in select.expressions if isinstance(item, exp.Alias)
            } if isinstance(select, exp.Select) else set()
            order = select.args.get("order")
            group = select.args.get("group")
            having = select.args.get("having")
            having_columns = having.find_all(exp.Column) if having is not None else ()
            for column in [*scope.columns, *having_columns]:
                if is_bare_session_keyword(column, include_system_user=False):
                    continue
                if column.find_ancestor(exp.Select) is not scope.expression:
                    continue
                normalized_col = normalize_identifiers(column.copy(), dialect="postgres").name
                if (not column.table and order is not None
                        and any(item.this.unnest() is column for item in order.expressions)
                        and normalized_col in aliases):
                    # PostgreSQL ORDER BY prefers an output alias to an input
                    # name. Its unquoted aliases fold case before comparison.
                    continue
                if group_uses_output_alias(column, normalized_col, group, aliases, exact_outputs):
                    continue
                source = None
                lookup_scope = scope
                while lookup_scope is not None:
                    sources = {
                        alias: item
                        for alias, (_node, item) in lookup_scope.selected_sources.items()
                    }
                    if column.table:
                        source = sources.get(column.table)
                    elif len(sources) == 1:
                        source = next(iter(sources.values()))
                    elif sources:
                        break
                    if source is not None:
                        break
                    lookup_scope = lookup_scope.parent
                if not isinstance(source, exp.Table) or id(source) not in model_ids:
                    continue
                name = output_names.get(column.name.lower())
                if name:
                    column.set("this", exp.to_identifier(name, quoted=True))
                    if column.table:
                        column.set("table", exp.to_identifier(source.alias_or_name, quoted=True))
                        column.set("db", None)
                        column.set("catalog", None)
    if input_dialect != "postgres":
        # The model relation is canonical SQL; the caller's outer tree is
        # native input. Render the canonical fragment through the same boundary
        # before embedding it, so its semantics and the author's both survive.
        relation = sqlglot.parse_one(
            render_tree_for_dialect(relation, target_dialect), read=target_dialect,
        )

    def _swap(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Table) and id(node) in model_ids:
            alias = node.alias or node.name
            return exp.Subquery(
                this=relation.copy(),
                alias=exp.TableAlias(this=exp.to_identifier(alias, quoted=True)),
            )
        return node

    served = tree.transform(_swap, copy=False)
    from src.rewrite.table_resolution import source_type_schema

    return render_tree_for_dialect(
        served, target_dialect, pg_canonical=input_dialect == "postgres",
        schema=source_type_schema(tables_by_id, columns_by_id),
    )
