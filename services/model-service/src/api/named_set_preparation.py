"""Prepare named-set binding statements without opening a database or HTTP session."""
from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

from shared.named_list_compiler import CompilationError, validate_stored_expression
from shared.semantic.mdx_named_set_references import named_set_reference_name
from shared.semantic.named_set_binding import NamedSetSurface, build_probe_for_named_set
from shared.semantic.named_set_references import (
    MAX_NAMED_SET_EXPRESSION_CHARS,
    binding_references as _binding_references,
    mdx_references as _mdx_references,
)


def _nested_references(expression: str) -> list[tuple[str, int, int, bool]]:
    return [
        (name, ref.node.start, ref.node.end, ref.node.kind == "name")
        for ref in _mdx_references(expression)
        if (name := named_set_reference_name(ref)) is not None
    ]


def named_set_dependency_names(expression: str) -> set[str]:
    try:
        return {name for name, *_ in _nested_references(expression)}
    except (ValueError, RecursionError):
        return set()


def expand_named_set_expression(
    ns: Any,
    definitions: dict[str, Any],
    *,
    deadline: float | None = None,
) -> tuple[str, set[str]] | None:
    """Resolve the same standalone references XMLA can inline, with bounded expansion."""
    dependencies: set[str] = set()
    expansion_budget = MAX_NAMED_SET_EXPRESSION_CHARS

    def expand(row: Any, ancestors: frozenset[str]) -> str:
        nonlocal expansion_budget
        if deadline is not None and time.time() >= deadline:
            raise TimeoutError
        expression = row.expression or ""
        expansion_budget -= max(len(expression), 1)
        if expansion_budget < 0:
            raise ValueError("Expanded MDX set is too large")
        replacements = []
        for name, start, end, bare in _nested_references(expression):
            if deadline is not None and time.time() >= deadline:
                raise TimeoutError
            child = definitions.get(name)
            if child is None:
                if bare:
                    raise ValueError("Unknown bare MDX set reference")
                continue
            if (
                name in ancestors or len(ancestors) > 10
                or child.list_type == "sql_fixed"
                or child.certification_status == "deprecated"
                or not child.expression
            ):
                raise ValueError("Unavailable or cyclic MDX set dependency")
            dependencies.add(name)
            replacements.append((start, end, expand(child, ancestors | {name})))
        if not replacements:
            return expression
        fragments = []
        previous_end = 0
        for start, end, child_expression in sorted(replacements):
            fragments.extend((expression[previous_end:start], child_expression))
            previous_end = end
        fragments.append(expression[previous_end:])
        return "".join(fragments)

    try:
        return expand(ns, frozenset({ns.name.lower()})), dependencies
    except (ValueError, RecursionError):
        return None


def prepare_named_set_probe(
    ns: Any, *, model_slug: str, surface: NamedSetSurface,
    expanded_expression: str | None, saved_sql: str | None,
) -> tuple[str, str | None] | None:
    """Build the same statement for catalogue discovery and reference lookup."""
    reference_chains = None
    definition = ns.builder_definition
    sql_fixed = getattr(ns, "list_type", None) == "sql_fixed"
    sql_defined = isinstance(definition, dict) and definition.get("type") == "sql_query"
    if definition and not sql_fixed:
        try:
            validate_stored_expression(definition, ns.expression)
        except (CompilationError, AttributeError, TypeError):
            return None
    expression = expanded_expression if expanded_expression is not None else ns.expression
    if not (sql_fixed or sql_defined):
        # Bind every reference in the expression XMLA executes, including
        # references used only for filtering or ranking its results.
        try:
            reference_chains = _binding_references(expression or "", surface)
        except (ValueError, RecursionError):
            return None
        ns = SimpleNamespace(id=getattr(ns, "id", None), dimensions=getattr(ns, "dimensions", None))
    sql = saved_sql or build_probe_for_named_set(ns, surface, model_slug, reference_chains=reference_chains)
    if sql:
        return sql, (expression or "") if reference_chains is not None else None
    return None
