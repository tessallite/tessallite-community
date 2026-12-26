"""A user-defined attribute (UDA) may use another UDA of its table (Bug-10639).

A UDA expression names columns. Each name resolves first to a physical column
of the UDA's own table (unchanged behaviour), and otherwise to another UDA of
the same table, which is an ordinary attribute: its governed expression is put
in place of the name, in brackets, before the result is rendered. References
are expanded recursively; a cycle is refused.

This is the only place that decides what a UDA name inside an expression
stands for. The renderers, aggregate grain resolver and model-service editor
use it to obtain an expression over physical columns.

Expansion builds SQL text. The persona-scoped binder and field surface use
the scoped-column rules to withhold a calculation that reads a restricted
physical column, including through another UDA.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

import sqlglot
from sqlglot import exp
from shared.sqlglot_compat import refuse_authored_byte_literals


class UdaReferenceError(ValueError):
    """A UDA reference cannot be resolved and expanded safely."""


def normalize_uda_expression_quoting(expression: str) -> str:
    """Normalise identifier quoting in a stored UDA expression to PostgreSQL style.

    UDA expressions stored in the DB may use backtick-quoted identifiers
    (BigQuery / MySQL style: ``EXTRACT(YEAR FROM `full_date`)``).  sqlglot's
    PostgreSQL parser rejects backtick quoting, raising "Invalid user-defined
    expression: Expecting )."

    Bug-5599: the substitution must only target backtick-quoted IDENTIFIERS,
    not backtick characters that happen to appear inside single-quoted string
    literals.  The expression is split on SQL string literals (single-quoted,
    handling '' escapes) so backtick normalisation is applied only to the
    non-literal segments, preserving string content verbatim.

    Architectural note (Bug-909): this regex pre-processor is intentional and
    correct.  SQLGlot cannot parse backtick-quoted identifiers in ``read="postgres"``
    mode, so the quoting must be normalised *before* parsing.
    """
    # Odd-indexed segments are string literals (including their quotes);
    # even-indexed segments are SQL code where backtick normalisation applies.
    parts = re.split(r"('(?:''|[^'])*')", expression)
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r"`([^`]+)`", r'"\1"', parts[i])
    return "".join(parts)


def _value(row: Any, name: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(name)
    return getattr(row, name, None)


def _key(value: Any) -> str:
    return str(value) if value is not None else ""


def _parse(expression: str) -> exp.Expression:
    normalized = normalize_uda_expression_quoting(expression)
    try:
        tree = sqlglot.parse_one(normalized, read="postgres")
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
        refuse_authored_byte_literals(unparsed_sql=normalized)
        raise
    refuse_authored_byte_literals(tree)
    return tree


class UdaPhysicalColumns:
    """Resolve the source spelling, preferring an exact column match."""

    def __init__(self, columns: Iterable[Any]):
        self._exact = {}
        self._folded: dict[str, list[Any]] = {}
        for column in columns:
            name = _value(column, "column_name")
            if name:
                self._exact[name] = column
                self._folded.setdefault(name.lower(), []).append(column)

    def resolve(self, column: exp.Column) -> Any:
        name = column.name
        # Preserve any source identifier the renderer could already read.
        # Only repair a spelling mismatch when there is one possible column.
        if name in self._exact:
            return self._exact[name]
        matches = self._folded.get(name.lower(), ())
        if len(matches) > 1:
            raise UdaReferenceError(f"Column {name!r} is ambiguous ignoring letter case")
        return matches[0] if matches else None

    def canonicalize(self, column: exp.Column, physical: Any) -> bool:
        name = _value(physical, "column_name")
        if column.name != name or (name != name.lower() and not column.this.args.get("quoted")):
            column.set("this", exp.to_identifier(name, quoted=True))
            return True
        return False


def uda_table_names(
    table_id: Any,
    udas: Iterable[Any],
    columns: Iterable[Any],
) -> tuple[set[str], dict[str, list[Any]]]:
    """Physical column names and UDAs (by lower-case name) of one table."""
    table_key = _key(table_id)
    physical = {
        str(_value(c, "column_name")).lower()
        for c in columns
        if _key(_value(c, "model_table_id")) == table_key
        and _value(c, "column_name")
    }
    by_name: dict[str, list[Any]] = {}
    for u in udas:
        if _key(_value(u, "table_id")) == table_key and _value(u, "name"):
            by_name.setdefault(str(_value(u, "name")).lower(), []).append(u)
    return physical, by_name


def uda_name_conflicts(
    name: str,
    table_id: Any,
    udas: Iterable[Any],
    columns: Iterable[Any],
    *,
    exclude_id: Any = None,
) -> bool:
    """Check an authored name against the same table namespace used in expressions."""
    physical, by_name = uda_table_names(table_id, udas, columns)
    key = name.lower()
    return key in physical or any(
        _value(row, "id") != exclude_id for row in by_name.get(key, ())
    )


def uda_table_qualifiers(table: Any) -> set[str]:
    """Names that may qualify a column in an expression owned by ``table``.

    Keep this resolution surface shared by the editor and every renderer so a
    same-table qualified UDA reference is expanded consistently, while a
    qualifier for another table cannot disappear during expansion.
    """
    out: set[str] = set()
    alias = _value(table, "alias")
    display_name = _value(table, "display_name")
    physical_name = str(_value(table, "physical_name") or "")
    if alias:
        out.add(str(alias).strip('"').lower())
    if display_name:
        out.add(str(display_name).strip('"').lower())
    parts = [p.strip('"') for p in physical_name.split(".") if p.strip('"')]
    if parts:
        out.add(parts[-1].lower())
    return out


def uda_table_qualifier_paths(table: Any) -> set[tuple[str, ...]]:
    """Complete relation paths accepted for a UDA's owning table.

    Aliases and display names are single-part identities. A physical name may
    be supplied at its table-only, schema/table, or complete qualification
    depth, but its components must match in order.
    """
    paths = {
        (name,)
        for name in uda_table_qualifiers(table)
        if name
    }
    physical_name = str(_value(table, "physical_name") or "")
    parts = [
        part.strip('"').lower()
        for part in physical_name.split(".")
        if part.strip('"')
    ]
    paths.update(tuple(parts[index:]) for index in range(len(parts)))
    return paths


def uda_table_qualifier_matches(table: Any, qualifier_parts: Iterable[str]) -> bool:
    """Whether the complete supplied relation path identifies ``table``."""
    supplied = tuple(
        str(part).strip('"').lower() for part in qualifier_parts if str(part)
    )
    return not supplied or supplied in uda_table_qualifier_paths(table)


def referenced_uda_names(expression: str, physical_column_names: set[str]) -> set[str]:
    """Lower-case names in ``expression`` that are not physical columns."""
    tree = _parse(expression)
    return {
        (col.name or "").lower()
        for col in tree.find_all(exp.Column)
        if col.name and col.name.lower() not in physical_column_names
    }


def expand_uda_expression(
    uda: Any,
    udas: Iterable[Any],
    columns: Iterable[Any],
    *,
    expression: str | None = None,
    owner_table: Any | None = None,
    dependencies: set[tuple[str, str]] | None = None,
    referenced_attribute_ids: set[str] | None = None,
) -> str:
    """Return ``uda``'s expression with references to sibling UDAs expanded.

    ``udas`` and ``columns`` may span the whole model (ORM rows, snapshot rows
    or dicts); only those of the UDA's own table are used. ``expression``
    overrides the stored text (the editor validates a proposed expression).
    ``owner_table`` supplies the existing table identity needed to validate
    SQL qualifiers before a sibling UDA name is expanded.
    Expressions retain their text when expansion and source column spelling
    leave the parsed expression unchanged.
    When supplied, ``dependencies`` collects the complete resolved UDA/physical
    column identities. An unresolved reference cannot certify that closure.
    ``referenced_attribute_ids`` collects the siblings expanded at any depth.
    """
    udas = list(udas)
    columns = list(columns)
    table_id = _value(uda, "table_id")
    _, by_name = uda_table_names(table_id, udas, columns)
    physical = UdaPhysicalColumns(
        column for column in columns if _key(_value(column, "model_table_id")) == _key(table_id)
    )
    text = expression if expression is not None else str(_value(uda, "expression") or "")

    def _expand(text: str, stack: tuple[str, ...]) -> tuple[exp.Expression, bool]:
        tree = _parse(text)
        changed = False

        def _swap(node: exp.Expression) -> exp.Expression:
            nonlocal changed
            if not isinstance(node, exp.Column) or not node.name:
                return node
            qualifier_parts = (node.catalog, node.db, node.table)
            if any(qualifier_parts):
                if owner_table is None or not uda_table_qualifier_matches(
                    owner_table, qualifier_parts
                ):
                    qualifier = ".".join(part for part in qualifier_parts if part)
                    raise UdaReferenceError(
                        f"Column qualifier {qualifier!r} does not identify the "
                        "user-defined attribute's table"
                    )
            name = node.name.lower()
            physical_column = physical.resolve(node)
            if physical_column is not None:
                if dependencies is not None:
                    column_id = _key(_value(physical_column, "id"))
                    if not column_id:
                        raise UdaReferenceError("The physical dependency has no unique stable identity")
                    dependencies.add(("physical_column", column_id))
                if physical.canonicalize(node, physical_column):
                    changed = True
                return node
            candidates = by_name.get(name)
            if not candidates:
                if dependencies is not None:
                    raise UdaReferenceError(f"Unknown user-defined attribute operand {node.name!r}")
                return node  # unknown names are the caller's validation error
            if len(candidates) != 1:
                raise UdaReferenceError(
                    f"Ambiguous user-defined attribute operand {node.name!r}: "
                    "multiple attributes have this name ignoring letter case"
                )
            target = candidates[0]
            target_key = _key(_value(target, "id"))
            if referenced_attribute_ids is not None:
                referenced_attribute_ids.add(target_key)
            if dependencies is not None:
                if not target_key:
                    raise UdaReferenceError("The calculated dependency has no stable identity")
                dependencies.add(("user_defined_attribute", target_key))
            if target_key in stack:
                raise UdaReferenceError(
                    "User-defined attribute references form a cycle: "
                    + " -> ".join([*_names(stack), str(_value(target, "name"))])
                )
            inner, _ = _expand(
                str(_value(target, "expression") or ""), stack + (target_key,)
            )
            changed = True
            return exp.Paren(this=inner)

        return tree.transform(_swap), changed

    def _names(stack: tuple[str, ...]) -> list[str]:
        names = {_key(_value(u, "id")): str(_value(u, "name")) for u in udas}
        return [names.get(k, k) for k in stack]

    root_key = _key(_value(uda, "id"))
    if dependencies is not None:
        if not root_key:
            raise UdaReferenceError("The calculated attribute has no stable identity")
        dependencies.add(("user_defined_attribute", root_key))
    tree, changed = _expand(text, (root_key,) if root_key else ())
    if not changed:
        return text
    return tree.sql(dialect="postgres")
