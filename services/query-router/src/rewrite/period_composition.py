"""The parts of a time-comparison statement, read from working tables (Bug-11028).

A time-comparison statement has three parts (``period_operations``): the
report cells, the member list of each period map, and the period operations
over them. With a ``PeriodComposition`` the source rewrite builds the same
statement, records the cells statement and each member statement as it would
run them, and reads both from named relations instead. The composed answer
(``composition.period_parts``) answers each part as a governed query of its
own, stages it, and runs this statement over the working tables.

Nothing here decides whether a statement may be composed; the recorded parts
are the evidence the decision compares with.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlglot import exp, parse_one

from shared.connector_qualify import identifier_node
from shared.semantic.sql_nodes import render

CELLS_RELATION = "tess_compose_cells"
MEMBERS_RELATION = "tess_compose_members_"


def _read_relation(relation: str, columns) -> str:
    """``SELECT "c1", "c2" FROM "relation"``, every name quoted as written."""
    return render(exp.Select(
        expressions=[exp.Column(this=identifier_node(name, strip_existing=False)) for name in columns],
    ).from_(exp.Table(this=identifier_node(relation, strip_existing=False)), copy=False))


@dataclass(frozen=True)
class MemberPart:
    """One member list: the model statement and today's rendering of it."""

    relation: str
    model_sql: str
    fields: tuple[str, ...]
    rows_sql: str


@dataclass
class PeriodComposition:
    """Collects today's parts while the statement reads them from relations."""

    # Today's cells statement (PostgreSQL form, before the semi-additive
    # step) and each private cell column with the expression it holds.
    cells_sql: str | None = None
    cells: dict[str, str] = field(default_factory=dict)
    members: dict[tuple, MemberPart] = field(default_factory=dict)
    # Period fields whose conditions the rewrite applies outside the cells,
    # and those of them chosen only by a filter (they join the grouping).
    lifted: frozenset[str] = frozenset()
    selected: frozenset[str] = frozenset()
    # A grouped-value or rewritten condition stage the cells part cannot carry.
    outer_predicates: bool = False

    # A routed render records the real statement. Derive its working-table
    # form only if the request actually tries composition.
    source_sql: str | None = None
    capture_source: bool = False
    calendar_indices: list[str] = field(default_factory=list)

    def combine(self) -> str | None:
        if not self.source_sql or not self.cells_sql or not self.members:
            return None
        tree = parse_one(self.source_sql, read="postgres")
        parts = [(self.cells_sql, CELLS_RELATION, self.cells)]
        parts.extend((m.rows_sql, m.relation, m.fields) for m in self.members.values())
        replacements = {
            parse_one(sql, read="postgres"): parse_one(_read_relation(name, fields), read="postgres")
            for sql, name, fields in parts
        }
        if len(replacements) != len(parts):
            return None
        seen = set()
        for subquery in list(tree.find_all(exp.Subquery)):
            replacement = replacements.get(subquery.this)
            if replacement is not None:
                seen.add(replacement)
                subquery.set("this", replacement.copy())
        return render(tree) if len(seen) == len(parts) else None

    def cells_relation(self, cells_sql: str, cells: dict[str, str]) -> str:
        """Record today's cells and read them from the cells relation."""
        self.cells_sql = cells_sql
        self.cells = dict(cells)
        return _read_relation(CELLS_RELATION, cells)

    def member_relation(
        self, map_key: tuple, model_sql: str, fields: list[str], rows_sql: str,
    ) -> str:
        """Record one member list and read it from its relation."""
        part = self.members.get(map_key)
        if part is None:
            part = MemberPart(
                relation=f"{MEMBERS_RELATION}{len(self.members)}",
                model_sql=model_sql, fields=tuple(fields), rows_sql=rows_sql,
            )
            self.members[map_key] = part
        return rows_sql if self.capture_source else _read_relation(part.relation, part.fields)
