"""Derived-expression leaf binding: stable leaf ids from the parsed FROM scope.

Spec: architecture_derived-grain-aggregate-routing.md, "Proof model" (leaf
identity: stable-UUID derived-expression leaves). The §3.2 dimension-to-relationship relabel resolver
was retired (Bug-10627 / Bug-10631, owner decision 2026-10-01).

This module is the pure resolution layer the binder calls when the deployed
snapshot is available. It resolves derived-expression leaves to STABLE ids
against the pinned :class:`DeployedShape`, using the parsed FROM scope — never a
logical/display/source name. Everything fails CLOSED: an unresolved, ambiguous,
cross-model or out-of-scope leaf yields no serving identity, so the router
routes to source.

Nothing here changes routed SQL on its own — the OFF-by-default routing flag gates
the whole derived-serving path. These records only become serving requests when a
production-built artifact carries matching stable ids.
"""
from __future__ import annotations

from dataclasses import replace
from typing import NamedTuple, Optional

from sqlglot import exp

from shared.semantic.derived_expression import CanonicalLeaf
from src.ir.logical_query import BoundColumnRef, LogicalQuery, raw_query_statement
from src.semantic.snapshot_resolver import DeployedShape

def build_from_scope_alias_map(
    query: LogicalQuery, shape: DeployedShape,
    *, semantic_relation_names: set[str] | None = None, model_id: str | None = None,
) -> dict[str, str]:
    """Map parsed FROM-scope alias/token -> deployed table_id (spec §3.1/§3.2).

    Walks the query's own FROM/JOIN tree (parsed with the query's input dialect,
    never regex) and builds ``alias-or-token -> table_id`` for every relation whose
    underlying table token resolves through the deployed table-name index. An alias
    that is ambiguous within the parsed scope, or whose table token is not in the
    deployed model, is OMITTED (poisoned) so a qualified leaf under it fails closed.

    The map keys are lower-cased. A relation contributes:
      - its explicit alias, when present;
      - the table token's terminal identifier, when no alias (bare ``FROM orders``).
    """
    out: dict[str, str] = {}
    poisoned: set[str] = set()
    seen: dict[str, Optional[str]] = {}
    raw = getattr(query, "raw_query", None)
    if not raw:
        return out
    try:
        ast = raw_query_statement(query)
    except Exception:
        return out

    def _add(key: Optional[str], table_id: Optional[str]) -> None:
        # Bug-7873b: poison on ANY conflicting alias/token reuse in the parsed
        # scope, INCLUDING a reuse where one (or both) sides resolve to an UNKNOWN
        # deployed table (``table_id is None``). The prior logic returned early on
        # ``table_id is None`` without recording the alias, so ``FROM unknown u JOIN
        # orders u`` left ``u`` resolving cleanly to ``orders`` — a qualified leaf
        # ``u.col`` would then bind to orders even though ``u`` is ambiguous in the
        # query. Now: an alias seen twice with DIFFERENT bindings (any of which may
        # be None) is poisoned; only a token that maps to a single known table_id
        # survives into ``out``.
        if not key:
            return
        k = key.lower()
        if k in poisoned:
            return
        if k in seen:
            if seen[k] != table_id:
                poisoned.add(k)
                out[k] = ""
                return
        else:
            seen[k] = table_id
        # Keep unresolved relations in the scope so a bare leaf cannot borrow
        # the only known table when another FROM relation was unresolved.
        out[k] = table_id or ""

    from sqlglot.optimizer.scope import traverse_scope

    from src.parsing.sql_parser import flatten_identity_derived_table
    from src.rewrite.model_scope import model_table_ids, physical_table_nodes

    admitted = getattr(query, "admitted_model_relations", None)
    if admitted is not None:
        # The parser captures expressions from this flattened statement.
        ast = flatten_identity_derived_table(ast)
        model_tables = model_table_ids(ast, admitted)
        tables = physical_table_nodes(ast)
        # A CTE or derived-table output is a query-local name, not a model
        # field: a leaf read through one has no model lineage of its own.
        for scope in traverse_scope(ast):
            for name, (_node, source) in scope.selected_sources.items():
                if not isinstance(source, exp.Table):
                    _add(name, None)
    else:
        model_tables = set()
        tables = ast.find_all(exp.Table)
    for tbl in tables:
        token = (tbl.name or "")
        if not token:
            continue
        qualified_token = ".".join(part.name for part in tbl.parts)
        table_id = shape.table_name_ids.get(qualified_token.lower())
        # A bound model relation uses the binder's complete identity. The
        # pre-bound callers still distinguish short semantic names from their
        # explicitly qualified physical owners.
        if id(tbl) in model_tables or (
            admitted is None and model_id and not tbl.db and not tbl.catalog
            and token.lower() in (semantic_relation_names or set())
        ):
            table_id = model_id
        # A table token absent from the deployed model index is recorded with a
        # None binding so a later conflicting reuse of the same alias/token still
        # poisons (see _add). A qualified leaf under an unknown-only token still
        # fails closed (it never enters ``out``).
        alias = tbl.alias or None
        if alias:
            _add(alias, table_id)
        else:
            _add(token, table_id)
    return out


def published_source_id(dimension, measure, shape: DeployedShape) -> str | None:
    """Only a bound, single-column field can supply physical serving lineage."""
    from shared.schemas.measure_kinds import is_plain_physical_standard

    if dimension is not None:
        if (getattr(dimension, "calc_expression", None)
                or getattr(dimension, "user_defined_attribute_id", None) is not None):
            return None
    elif (measure is None or not is_plain_physical_standard(measure)
          or getattr(measure, "cross_model_source_measure_id", None) is not None
          or getattr(measure, "cross_model_source_model_id", None) is not None):
        return None
    field = dimension if dimension is not None else measure
    column_id = getattr(field, "source_column_id", None)
    column = shape.columns_by_id.get(str(column_id)) if column_id is not None else None
    if not column or not column.get("model_table_id"):
        return None
    key = (str(column["model_table_id"]), str(column.get("column_name") or "").lower())
    # A missing or ambiguous physical key cannot prove serving lineage.
    return str(column_id) if shape.qualified_column_ids.get(key) == str(column_id) else None


def resolve_leaf_column_ids(
    leaves: list[CanonicalLeaf],
    *,
    shape: DeployedShape,
    alias_map: dict[str, str],
) -> Optional[list[tuple[str, str]]]:
    """Resolve an ordered leaf tuple to ordered ``(table_id, column_id)`` (spec §3.1).

    ALL-OR-NOTHING: returns the ordered list ONLY when every leaf resolves to a
    stable deployed column id; otherwise returns ``None`` so the whole expression
    withholds serving lineage. A qualified leaf resolves through the FROM-scope
    alias map + deployed qualified column index; an unqualified leaf resolves only
    when the parsed FROM scope fixes exactly one deployed table. A model relation
    resolves through the query-local published fields keyed by the model id to the
    field's single source column, under the same withheld-column filter the
    binder applies to the index. Uniqueness across the whole model is
    insufficient. Order is preserved exactly.
    """
    resolved: list[tuple[str, str]] = []
    for leaf in leaves:
        if leaf.qualifier:
            table_id = alias_map.get(leaf.qualifier.lower())
        elif len(alias_map) == 1:
            table_id = next(iter(alias_map.values()))
        else:
            return None
        if not table_id:
            return None
        col_id = shape.qualified_column_ids.get((table_id, leaf.name))
        if not col_id:
            return None
        column = shape.columns_by_id.get(str(col_id)) or {}
        resolved.append((str(column.get("model_table_id") or table_id), str(col_id)))
    return resolved


def bind_expression_leaves(
    leaves: list[CanonicalLeaf],
    *,
    model_id: str,
    shape: DeployedShape,
    alias_map: dict[str, str],
) -> Optional[list[BoundColumnRef]]:
    """Bind ordered leaves to BoundColumnRef with stable table_id + column_id.

    Returns ``None`` (withhold all lineage) when any leaf is unresolved/ambiguous/
    out-of-scope (spec §3.1 all-or-nothing). The physical name and logical name are
    diagnostics only; the stable ids are the serving evidence.
    """
    resolved = resolve_leaf_column_ids(leaves, shape=shape, alias_map=alias_map)
    if resolved is None:
        return None
    out: list[BoundColumnRef] = []
    for leaf, (table_id, column_id) in zip(leaves, resolved):
        col = shape.columns_by_id.get(column_id) or {}
        phys = col.get("column_name") or leaf.name
        out.append(BoundColumnRef(
            model_id=str(model_id),
            table_id=str(table_id),
            column_id=str(column_id),
            physical_column=str(phys),
            logical_name=leaf.name,
        ))
    return out


class ResolvedField(NamedTuple):
    dimension_id: str | None = None
    measure_id: str | None = None
    column_id: str | None = None


def fold_resolved_fields(fields: dict[str, ResolvedField]) -> dict[str, ResolvedField]:
    """Canonical leaves can only claim identities shared by every spelling."""
    folded: dict[str, ResolvedField] = {}
    for name, field in fields.items():
        key = name.lower()
        if key in folded and folded[key] != field:
            # Sharing a physical column does not imply sharing a time level
            # or measure membership. A collision stays unresolved.
            folded[key] = ResolvedField()
        else:
            folded[key] = field
    return folded


def retain_resolved_field_ids(
    inputs: list[BoundColumnRef],
    leaves: list[CanonicalLeaf],
    *,
    fields: dict[str, ResolvedField],
    semantic_qualifiers: set[str] | None = None,
    unqualified_semantic: bool = True,
) -> list[BoundColumnRef]:
    """Carry the binder's semantic resolution without changing serving lineage.

    Unqualified references and validated model aliases take a semantic identity.
    An unqualified reference does not when the FROM scope holds a query-local
    relation, whose outputs can reuse a published field's name.
    A qualified raw leaf keeps its own FROM-scoped identity; if diagnostic inputs
    collapsed qualifiers, it must not borrow a semantic field's identity.
    Map keys use the canonical leaves' lowercase spelling. Conflicting bound
    identities poison that key; no semantic or physical lookup happens here.
    """
    qualifiers = semantic_qualifiers or set()
    semantic = {leaf.name.lower() for leaf in leaves
                if (not leaf.qualifier and unqualified_semantic)
                or (leaf.qualifier and leaf.qualifier.lower() in qualifiers)}
    physical = {leaf.name.lower() for leaf in leaves
                if leaf.qualifier and leaf.qualifier.lower() not in qualifiers}
    semantic_names = semantic - physical
    out: list[BoundColumnRef] = []
    for item in inputs:
        reference = (item.logical_name or item.physical_column).lower()
        if reference in semantic_names:
            field = fields.get(reference, ResolvedField())
            item = replace(
                item,
                dimension_id=field.dimension_id,
                measure_id=field.measure_id,
            )
        out.append(item)
    return out
