"""Names and filters of a DAX query (Bug-10554).

``Names`` resolves the model columns and measures a DAX query refers to
against the persona's governed metadata. ``condition`` and ``filter_table``
turn DAX conditions and filter tables into SQL predicates over the model; the
query router binds and secures them. Specification:
``docs/architecture/architecture_dax-translation.md``.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from shared.connector_qualify import quote_identifier, quote_literal
from shared.semantic.field_compatibility import is_time_level
from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map
from shared.semantic.variant_date import (
    DateReference,
    hierarchy_date_source,
    same_date,
    variant_date_reference,
)
from shared.type_family import calendar_kind

from .dax_ast import Node
from .tabular_model import tabular_type


@dataclass(frozen=True)
class Filter:
    """One SQL predicate and the model columns it constrains."""

    columns: frozenset[str]
    sql: str


def qi(name: str) -> str:
    return quote_identifier("postgresql", name)


class Names:
    """Model columns and measures of the persona's surface."""

    def __init__(
        self,
        measures_meta: list[dict[str, Any]],
        dimensions_meta: list[dict[str, Any]],
        hierarchy_meta: list[dict[str, Any]] | None,
        table_name: str | None = None,
        *,
        hierarchy_aliases: dict[str, str] | None = None,
        column_aliases: dict[str, str] | None = None,
    ) -> None:
        self.dim_names, self._levels, self._defaults = resolve_hierarchy_dimension_map(
            dimensions_meta, hierarchy_meta or [],
        )
        # Accept both the published Tabular qualifier and its model name.
        self._hierarchy_aliases = {
            alias.casefold(): original.lower() for alias, original in (hierarchy_aliases or {}).items()
        }
        for alias, original in self._hierarchy_aliases.items():
            self._defaults[alias] = self._defaults[original]
        self._column_aliases = {alias.casefold(): name for alias, name in (column_aliases or {}).items()}
        self.table_name = table_name
        #: Columns that hold dates: the date argument of a time function.
        self.date_columns = {
            str(d.get("name")) for d in dimensions_meta
            if d.get("name") and calendar_kind(d.get("data_type"))
        }
        self.column_identities = {
            str(d.get("name")): ("column", str(d["source_column_id"]))
            if d.get("source_column_id") else ("uda", str(d["user_defined_attribute_id"]))
            for d in dimensions_meta
            if bool(d.get("source_column_id")) != bool(d.get("user_defined_attribute_id"))
        }
        self.column_identities.update({
            d["name"]: ("dimension", str(d["id"]))
            for d in dimensions_meta if d.get("is_backed_attribute") and d.get("id") and d.get("name")
        })
        self._period_keys = self.column_identities.copy()
        self._date_keys = self.date_columns.copy()
        dimension_names = {str(d["id"]): d["name"] for d in dimensions_meta if d.get("id") and d.get("name")}
        hierarchy_periods: list[tuple[DateReference | None, set[str], dict[str, bool]]] = []
        for hierarchy in hierarchy_meta or []:
            name = str(hierarchy.get("name") or "").strip()
            levels = self._levels.get(name.lower(), {})
            date = hierarchy_date_source(hierarchy)
            period_levels = set()
            for level in hierarchy.get("levels") or []:
                level_name = str(level.get("name") or "").strip()
                column = levels.get(level_name.lower())
                if column is None:
                    continue
                key = level.get("key_attribute") or {}
                source = key.get("source") or level.get("key_attribute_source") or "physical_column"
                kind = {"physical_column": "column", "user_defined_attribute": "uda"}.get(source)
                key_id = key.get("id") or level.get("key_attribute_id")
                identity = (kind, str(key_id)) if kind and key_id else None
                # A virtual level can be referenced by its qualified name even
                # when the resolver uses its unique bare name for Hierarchy[Level].
                qualified = f"{hierarchy.get('model_hierarchy_name', name)}.{level_name}"
                names = {column, qualified} & self.dim_names
                if identity is not None:
                    for alias in names:
                        self._period_keys.setdefault(alias, identity)
                if calendar_kind(level.get("data_type") or key.get("data_type")):
                    self._date_keys.update(names)
                if (date or hierarchy.get("period_measure_matches")
                        or hierarchy.get("dimension_kind") == "time" or level.get("time_unit")):
                    period_levels.update(names)
                    period_levels.update(
                        dimension_names[str(key)] for key in level.get("key_dimension_ids") or []
                        if str(key) in dimension_names
                    )
            if period_levels:
                hierarchy_periods.append((date, period_levels, hierarchy.get("period_measure_matches") or {}))
        self._hierarchy_periods = []
        for date, levels, matches in hierarchy_periods:
            keys = {self._period_keys[level] for level in levels if level in self._period_keys}
            aliases = {name for name, key in self._period_keys.items() if key in keys}
            self._hierarchy_periods.append((date, levels | aliases, matches))
        self._unresolved_periods = {
            d["name"] for d in dimensions_meta
            if d.get("name") and (is_time_level(SimpleNamespace(**d)) or d.get("time_grain"))
        }.difference(*(levels for _, levels, _ in self._hierarchy_periods))
        #: The value a blank cell equals beside a column of each tabular type
        #: (``col = BLANK()`` is true for "", 0 and FALSE; review A-2).
        self._blank_equal = {
            str(d.get("name")): _BLANK_EQUAL.get(tabular_type(d.get("data_type")))
            for d in dimensions_meta
        }
        #: Each column's tabular type: what a comparison may set beside it.
        self.column_types = {str(d.get("name")): tabular_type(d.get("data_type")) for d in dimensions_meta}
        #: Text columns: a comparison a user writes ignores letter case there.
        self.text_columns = {name for name, kind in self.column_types.items() if kind == "string"}
        self.measures = {
            str(m.get("name") or "").strip().casefold(): m
            for m in measures_meta if str(m.get("name") or "").strip()
        }
        self._variants = {
            (str(m.get("variant_of_measure_id")), str(m.get("variant_kind"))): str(m.get("name"))
            for m in measures_meta if m.get("variant_kind") and m.get("variant_of_measure_id")
        }
        self._measures_by_id = {str(m["id"]): m for m in measures_meta if m.get("id") is not None}
        self._period_dependencies: dict[str, set[str]] = {}

    def measure(self, name: str) -> dict[str, Any] | None:
        return self.measures.get(name.strip().casefold())

    def period_dependencies(self, variant: dict[str, Any]) -> set[str]:
        """Group keys that cannot narrow a period statement's input."""
        name = variant["name"]
        if name not in self._period_dependencies:
            logical_dates = variant.get("period_date_dimension_ids")
            date_keys: set[tuple[str, str]] = set()
            if logical_dates is not None:
                date = None
                date_keys = {("dimension", str(key)) for key in logical_dates}
                date_known = variant.get("period_date_known", bool(date_keys))
            else:
                base = self._measures_by_id.get(str(variant.get("variant_of_measure_id")))
                date = variant_date_reference(variant, base)
                date_known = date is not None
            columns = self._unresolved_periods | {
                column for column in self._date_keys
                if not date_known or column not in self._period_keys
            }
            columns.update(
                column for column, key in self._period_keys.items()
                if key in date_keys or same_date(key, date)
            )
            for source, levels, matches in self._hierarchy_periods:
                dependent = matches.get(str(variant.get("id")))
                if dependent is None:
                    # A legacy or incomplete catalogue gives no proof that
                    # two distinct physical date keys are independent.
                    dependent = (date is None or source is None or same_date(source, date)
                                 or source[0] == date[0] == "column")
                if dependent:
                    columns.update(levels)
            self._period_dependencies[name] = columns
        return self._period_dependencies[name]

    def variant(self, measure: dict[str, Any], kind: str,
                date_identity: tuple[str, str] | None) -> dict[str, Any]:
        name = self._variants.get((str(measure.get("id") or ""), kind))
        if name is None:
            raise ValueError(
                f"DAX time-intelligence function {kind}({measure.get('name')}) requires a "
                "matching time-variant measure that is not defined on this model; "
                "refusing to fall back to the base measure."
            )
        variant = self.measures[name.casefold()]
        logical_dates = variant.get("period_date_dimension_ids")
        if logical_dates is not None:
            matches = date_identity is not None and date_identity[0] == "dimension" and (
                date_identity[1] in {str(key) for key in logical_dates}
            )
        else:
            column, uda = variant.get("date_dimension_column_id"), variant.get("date_dimension_uda_id")
            identity = (("column", str(column)) if column else ("uda", str(uda))) if bool(column) != bool(uda) else None
            matches = date_identity is not None and identity == date_identity
        if not matches:
            raise ValueError("DAX period variant is not defined on the requested date.")
        return variant

    def table(self, name: str | None, *, allow_hierarchy: bool = True) -> None:
        """Validate the model table, allowing hierarchy qualifiers for columns."""
        if not name or self.table_name is None:
            return
        key = name.strip().strip("'").casefold()
        declared_hierarchy = key in self._levels or key in self._defaults
        if key != self.table_name.casefold() and declared_hierarchy and not allow_hierarchy:
            raise ValueError(
                f"Unknown DAX table '{name}'; it is a hierarchy, so name its level columns."
            )
        hierarchy = allow_hierarchy and declared_hierarchy
        if key != self.table_name.casefold() and not hierarchy:
            raise ValueError(
                f"Unknown DAX table '{name}'; this model has one table, '{self.table_name}'."
            )

    def blank_equal(self, column: str) -> str | None:
        """SQL for the non-blank value a blank cell equals in *column* under
        DAX ``=``, or ``None`` (a date column)."""
        return self._blank_equal.get(column)

    def column(self, node: Node) -> str:
        """The model column a column reference names (strict)."""
        if node.kind != "column":
            raise ValueError(f"Expected a column reference, found '{node.text[:60]}'.")
        self.table(node.table)
        qualifier = (node.table or "").strip().casefold()
        column = node.name.strip()
        if not qualifier or (self.table_name and qualifier == self.table_name.casefold()):
            if name := self._column_aliases.get(column.casefold()):
                return name
        # A published column qualified by the model table keeps its identity
        # even when a legacy hierarchy qualifier has the same name as the table.
        if self.table_name and qualifier == self.table_name.casefold() and qualifier in self._levels:
            if column in self.dim_names:
                return column
            matches = [name for name in self.dim_names if name.casefold() == column.casefold()]
            if len(matches) == 1:
                return matches[0]
        return resolve_column(
            column, self._hierarchy_aliases.get(qualifier, node.table),
            self.dim_names, self._levels, self._defaults,
        )


def resolve_column(
    raw_name: str,
    hint: str | None,
    dim_names: set[str],
    levels: dict[str, dict[str, str]],
    defaults: dict[str, str],
) -> str:
    """A column name, a hierarchy level (``Hierarchy[Level]``) or a unique
    level name, resolved to the model column it reads."""
    name = (raw_name or "").strip()
    key = (hint or "").strip().casefold()
    by_level = levels.get(key)
    if by_level:
        resolved = by_level.get(name.casefold())
        if resolved:
            return resolved
        raise ValueError(f"Unknown DAX column reference '{hint}[{name}]'.")
    if key in defaults and name.casefold() in {"all", "(all)"}:
        return defaults[key]
    if name in dim_names:
        return name
    matches = [d for d in dim_names if d.casefold() == name.casefold()]
    if len(matches) == 1:
        return matches[0]
    candidates = {lv[name.casefold()] for lv in levels.values() if name.casefold() in lv}
    hierarchies = sorted(h for h, lv in levels.items() if name.casefold() in lv)
    if len(candidates) == 1:
        return next(iter(candidates))
    if len(candidates) > 1:
        raise ValueError(
            f"Ambiguous DAX column reference '{name}': matches multiple hierarchies "
            f"({', '.join(hierarchies)})."
        )
    if name.casefold() in defaults:
        return defaults[name.casefold()]
    raise ValueError(f"Unknown DAX column reference '{name}'.")


# ---------------------------------------------------------------------------
# Literals and conditions
# ---------------------------------------------------------------------------

_COMPARE = {"=": "=", "==": "=", "<>": "<>", "<": "<", ">": ">", "<=": "<=", ">=": ">="}
_FLIP = {"=": "=", "==": "==", "<>": "<>", "<": ">", ">": "<", "<=": ">=", ">=": "<="}


def literal_sql(node: Node) -> str | None:
    """SQL for a DAX literal; ``None`` stands for BLANK()."""
    if node.kind == "number":
        return node.text  # the grammar admits plain decimal numbers only
    if node.kind == "string":
        return quote_literal("postgresql", str(node.value))
    if node.kind == "unary" and node.name == "-" and node.items[0].kind == "number":
        return "-" + literal_sql(node.items[0])
    if node.kind == "call":
        args = node.items
        if node.name == "BLANK" and not args:
            return None
        if node.name in ("TRUE", "FALSE") and not args:
            return node.name
        numbers = [a.value for a in args if a.kind == "number"]
        if node.name == "DATE" and len(args) == 3 and len(numbers) == 3:
            y, m, d = (int(v) for v in numbers)
            return f"CAST('{y:04d}-{m:02d}-{d:02d}' AS DATE)"
        if node.name == "DATETIME" and len(args) == 6 and len(numbers) == 6:
            y, m, d, h, mi, s = (int(v) for v in numbers)
            return f"CAST('{y:04d}-{m:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}' AS TIMESTAMP)"
    raise ValueError(f"Expected a literal value in a DAX filter, found '{node.text[:60]}'.")


def literal_type(node: Node) -> str | None:
    """The tabular type of a DAX filter literal; None for BLANK()."""
    if node.kind == "unary" and node.name == "-" and node.items:
        return literal_type(node.items[0])
    if node.kind == "number":
        return "int64" if node.text.strip().isdigit() else "double"
    if node.kind == "string":
        return "string"
    if node.kind == "call" and node.name in ("TRUE", "FALSE"):
        return "boolean"
    if node.kind == "call" and node.name in ("DATE", "DATETIME"):
        return "datetime"
    return None


def _check_comparable(left: str | None, right: str | None) -> None:
    from .dax_measures import check_comparable

    check_comparable(left, right)


_NEGATE = {"=": "<>", "<>": "=", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
_BLANK_EQUAL = {"string": quote_literal("postgresql", ""), "int64": "0", "double": "0", "boolean": "FALSE"}


def condition(node: Node, names: Names, negate: bool = False) -> Filter:
    """A boolean DAX condition over model columns as one SQL predicate.

    DAX conditions are two-valued: a blank cell compares as 0 beside a number
    and "" beside a text (``==`` is strict), so ``col = BLANK()`` also holds
    for "", 0 and FALSE. ``IN`` and ``ISBLANK`` are strict: a blank matches
    only BLANK() (review A-17). A text comparison ignores letter case, as in
    Analysis Services (owner answers 12 and 13); ``TREATAS`` stays exact. ``NOT`` is pushed down to the comparisons, and
    a comparison a blank cell satisfies also admits NULL, so SQL's unknown
    never decides the filter (review A-2).
    """
    if node.kind == "binary" and node.name in ("&&", "||"):
        left, right = (condition(item, names, negate) for item in node.items)
        joiner = "AND" if (node.name == "&&") != negate else "OR"
        return Filter(left.columns | right.columns, f"({left.sql} {joiner} {right.sql})")
    if node.kind == "call" and node.name in ("AND", "OR") and len(node.items) == 2:
        left, right = (condition(item, names, negate) for item in node.items)
        joiner = "AND" if (node.name == "AND") != negate else "OR"
        return Filter(left.columns | right.columns, f"({left.sql} {joiner} {right.sql})")
    if (node.kind == "unary" and node.name == "NOT") or (
            node.kind == "call" and node.name == "NOT" and len(node.items) == 1):
        return condition(node.items[0], names, not negate)
    if node.kind == "call" and node.name == "ISBLANK" and len(node.items) == 1:
        column = names.column(node.items[0])
        return Filter(frozenset({column}), f"{qi(column)} {'IS NOT NULL' if negate else 'IS NULL'}")
    if node.kind == "binary" and node.name == "IN":
        column = names.column(node.items[0])
        if node.items[1].kind == "table_ctor":
            for item in node.items[1].items:
                _check_comparable(names.column_types.get(column), literal_type(item))
        return _in_list(column, node.items[1], negate=negate, fold_case=column in names.text_columns)
    if node.kind == "binary" and node.name in _COMPARE:
        left, right = node.items
        operator, dax_op = _COMPARE[node.name], node.name
        flipped = left.kind != "column"
        if flipped:
            left, right = right, left
            operator, dax_op = _FLIP[operator], _FLIP[dax_op]
        column = names.column(left)
        types = (names.column_types.get(column), literal_type(right))
        _check_comparable(*(types[::-1] if flipped else types))
        value = literal_sql(right)
        if value is None:
            if operator not in ("=", "<>"):
                raise ValueError("A DAX comparison with BLANK() must be = or <>.")
            equal = (operator == "=") != negate
            # ``==`` is strict: only a blank cell equals BLANK() (review R3-A-18).
            same = None if dax_op == "==" else names.blank_equal(column)
            if same is None:
                sql = f"{qi(column)} {'IS NULL' if equal else 'IS NOT NULL'}"
            elif equal:
                sql = f"({qi(column)} IS NULL OR {qi(column)} = {same})"
            else:
                sql = f"{qi(column)} <> {same}"
            return Filter(frozenset({column}), sql)
        blank = _blank_passes(dax_op, right) != negate
        target = qi(column)
        if right.kind == "string" and column in names.text_columns:
            target, value = _folded(target), _folded(value)
        test = f"{target} {_NEGATE[operator] if negate else operator} {value}"
        return Filter(frozenset({column}), _with_blank(column, test, blank))
    raise ValueError(f"Unsupported DAX filter condition '{node.text[:80]}'.")


def _blank_passes(dax_op: str, literal: Node) -> bool:
    """Whether a blank cell satisfies ``blank <dax_op> literal`` under DAX's
    blank rules, decided by the gateway's one DAX comparison."""
    from .dax_measures import _compare

    if literal.kind == "number":
        value: Any = float(literal.value)
    elif literal.kind == "string":
        value = literal.value
    elif literal.kind == "unary" and literal.items and literal.items[0].kind == "number":
        value = -float(literal.items[0].value)
    elif literal.kind == "call" and literal.name in ("TRUE", "FALSE") and not literal.items:
        value = literal.name == "TRUE"
    else:
        value = 1.0  # DATE/DATETIME: a positive day number, so blank sorts first
    return _compare(dax_op, None, value)


def _folded(sql: str) -> str:
    """*sql* compared without regard to letter case (owner answer 12)."""
    return f"LOWER({sql})"


def _with_blank(column: str, test: str, blank_passes: bool) -> str:
    """*test* for non-blank cells; a blank cell passes only when DAX says so
    (a SQL comparison with NULL is never true, so it fails otherwise)."""
    return f"({qi(column)} IS NULL OR {test})" if blank_passes else test


def _in_list(column: str, values: Node, *, negate: bool = False, fold_case: bool = False) -> Filter:
    """``col IN {...}`` (DAX ``IN`` and TREATAS): strict, so a blank cell
    matches only a BLANK() value, never 0 or "" (review A-17). With
    *fold_case* (DAX ``IN`` on a text column) text values ignore letter case;
    TREATAS, which Power BI fills with values picked from the column, stays
    exact, so a source holding ``Card`` and ``CARD`` keeps them apart
    (owner answer 13)."""
    if values.kind != "table_ctor":
        raise ValueError("DAX IN needs a list of values in braces.")
    literals = [literal_sql(v) for v in values.items]
    present = [v for v in literals if v is not None]
    blank = (len(present) < len(literals)) != negate
    if not present:
        sql = f"{qi(column)} IS NULL" if blank else ("1 = 0" if not negate else f"{qi(column)} IS NOT NULL")
        return Filter(frozenset({column}), f"({sql})")
    target = qi(column)
    if fold_case and all(v.kind == "string" for v in values.items if literal_sql(v) is not None):
        target, present = _folded(target), [_folded(v) for v in present]
    test = f"{target} {'NOT IN' if negate else 'IN'} ({', '.join(present)})"
    return Filter(frozenset({column}), f"({_with_blank(column, test, blank)})")


def treatas(node: Node, names: Names) -> Filter:
    """``TREATAS({values}, col, ...)`` as an IN list (rows for several columns)."""
    if len(node.items) < 2:
        raise ValueError("DAX TREATAS needs a list of values and at least one column.")
    values, columns = node.items[0], [names.column(c) for c in node.items[1:]]
    if len(columns) == 1:
        return _in_list(columns[0], values)
    if values.kind != "table_ctor":
        raise ValueError("DAX TREATAS needs a list of values in braces.")
    rows = []
    for row in values.items:
        cells = row.items if row.kind == "tuple" else (row,)
        if len(cells) != len(columns):
            raise ValueError("Each TREATAS row needs one value per column.")
        tests = []
        for column, cell in zip(columns, cells):
            value = literal_sql(cell)
            tests.append(f"{qi(column)} IS NULL" if value is None else f"{qi(column)} = {value}")
        rows.append("(" + " AND ".join(tests) + ")")
    return Filter(frozenset(columns), "(" + (" OR ".join(rows) or "1 = 0") + ")")


def column_table(node: Node, names: Names) -> str | None:
    """The column of ``VALUES(col)``, ``DISTINCT(col)``, ``ALL(col)`` (also
    under ``KEEPFILTERS``), or ``None`` for the model's table itself."""
    if node.kind == "call" and node.name == "KEEPFILTERS" and len(node.items) == 1:
        return column_table(node.items[0], names)
    if node.kind == "call" and node.name in ("VALUES", "DISTINCT", "ALL", "ALLNOBLANKROW") \
            and len(node.items) == 1 and node.items[0].kind == "column":
        return names.column(node.items[0])
    if node.kind in ("table", "ident"):
        names.table(node.name)
        return None
    if node.kind == "call" and node.name in ("ALL", "VALUES") and len(node.items) == 1 \
            and node.items[0].kind in ("table", "ident"):
        names.table(node.items[0].name, allow_hierarchy=node.name != "ALL")
        return None
    raise ValueError(f"Unsupported DAX filter table '{node.text[:80]}'.")
