"""The limit on members that the filters of an MDX statement name."""
from __future__ import annotations

from collections.abc import Iterable

from shared.filter_member_limit import require_filter_member_limit
from src.dax.member_uname import member_key_identity, parse_member_uname
from src.dax.mdx_statement_sets import normalize_set_name
from src.dax.ts_mdx_parser import embedded_expressions, parse_mdx


def require_mdx_filter_member_limit(statement: str) -> None:
    """Refuse a statement that filters one field by too many members.

    This reads the text only, so it runs before any member is looked up. It
    counts what the slicer and the subselects name, and what the calculated
    members and sets that they use name. Rows and columns are not a filter;
    a level, its children and an All member name no members.
    """
    parsed = parse_mdx(statement)
    if parsed.has_error:
        return  # The statement checks own the message for a syntax error.
    declared: dict[str, str] = {}
    pending: list[str] = []
    scope = parsed
    while scope is not None:
        for entry in (*scope.with_members, *scope.with_sets):
            declared[normalize_set_name(entry.name)] = entry.expression
        pending.append(scope.where_text)
        if scope is not parsed:
            pending.extend(axis.raw_expr for axis in scope.axes)
        scope = scope.subselect

    _require_limit(pending, declared)


def require_evaluated_filter_limit(members: Iterable[str]) -> None:
    """Refuse a filter set that evaluates to too many members of one field.

    A saved list or a set function names its members only after it has been
    evaluated; this runs on them before they are written into the statement.
    """
    _require_limit(["{" + ", ".join(members) + "}"], {})


def _require_limit(pending: list[str], declared: dict[str, str]) -> None:
    """Count the members in *pending* and in the *declared* names it uses."""
    selected: dict[str, set[tuple]] = {}
    fields: dict[str, str] = {}
    while pending:
        text = pending.pop()
        if not text.strip():
            continue
        for expression in embedded_expressions(text):
            for node in expression.walk():
                if node.kind != "ref":
                    continue
                definition = declared.pop(normalize_set_name(node.text), None)
                if definition is not None:
                    pending.append(definition)
                    continue
                hierarchy, level, grammar, keys = parse_member_uname(node.text)
                if grammar in {"key", "caption"}:
                    name = hierarchy.casefold()
                    fields.setdefault(name, node.segments[1].text)
                    selected.setdefault(name, set()).add(
                        ((level or "").casefold(), *map(member_key_identity, keys))
                    )
    for name, members in selected.items():
        require_filter_member_limit(fields[name], members)
