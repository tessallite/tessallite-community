"""Measure join keys in the statement that produces a stored generation.

Each scalar subquery returns one constant per build. Cross-database writers
consume those columns before streaming. CTAS writers read the constants from
the new table, never from a second, potentially newer, source snapshot.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from sqlglot import exp

from shared.connector_qualify import (
    column_node, coerce_join_types, identifier_node, is_date_anchor_type, is_integer_type,
    quote_identifier, quote_table_ref, registered_relation,
)
from shared.pocket.incremental import build_key_integrity_probe_sql
from shared.semantic.join_keyword import LEFT_TOKENS, RIGHT_TOKENS, normalise_token
from shared.semantic.materialization_plan import translate_canonical, translate_canonical_at
from shared.source_snapshot import SourceMoment

_DATABASE_DEFAULT = "__database_default__"


def _candidate_keys(
    shape: Any, rendered_tables: dict, join_ids: list[str] | None,
) -> Iterator[tuple[Any, str, str, exp.Expression, bool]]:
    """Plain, elidable keys on the rendered relations, and whether each needs a comparison rule."""
    tables = {str(k): v for k, v in (rendered_tables or {}).items()}
    columns = getattr(shape, "columns_by_id", None) or {}
    keys: dict[str, set[str]] = {}
    for cid, column in columns.items():
        if column.get("is_primary_key"):
            keys.setdefault(str(column.get("model_table_id")), set()).add(str(cid))

    for join in getattr(shape, "join_rows", None) or ():
        if join_ids is None or str(join.get("id")) not in join_ids or join.get("key_pairs") is not None:
            continue
        token = normalise_token(join.get("join_type"))
        if token not in LEFT_TOKENS | RIGHT_TOKENS:
            continue
        far, near = ("right", "left") if token in LEFT_TOKENS else ("left", "right")
        tid, other = str(join.get(f"{far}_table_id")), str(join.get(f"{near}_table_id"))
        cid, peer = str(join.get(f"{far}_column_id")), str(join.get(f"{near}_column_id"))
        if tid not in tables or other not in tables or keys.get(tid) != {cid}:
            continue
        col, counterpart = columns[cid], columns.get(peer, {})
        if str(counterpart.get("model_table_id")) != other:
            continue
        dtype, peer_type = col.get("data_type"), counterpart.get("data_type")
        if not dtype or not peer_type or not col.get("column_name"):
            continue
        key = column_node("k", col["column_name"], strip_existing=False)
        operand, opposite = coerce_join_types(key, dtype, exp.column("peer"), peer_type)
        # An implicit conversion (e.g. string to number) can collapse distinct
        # values. Only compare like types, integer widths or our explicit cast.
        if (dtype.lower() != peer_type.lower() and not (is_integer_type(dtype) and is_integer_type(peer_type))
                and not isinstance(operand, exp.Cast) and not isinstance(opposite, exp.Cast)):
            continue
        # Only whole-number and date/time keys have no collation.
        needs_rule = not all(is_integer_type(t) or is_date_anchor_type(t) for t in (dtype, peer_type))
        yield tables[tid], cid, peer, operand, needs_rule


def columns_needing_rule(shape: Any, rendered_tables: dict, join_ids: list[str] | None) -> set[str]:
    """Columns of the keys whose join comparison depends on a comparison rule of the source."""
    return {
        column
        for _table, cid, peer, _operand, needs_rule in _candidate_keys(shape, rendered_tables, join_ids)
        if needs_rule for column in (cid, peer)
    }


def build_key_checks(
    shape: Any, rendered_tables: dict, join_ids: list[str] | None,
    source_rules: Mapping[str, str | None] | None = None,
) -> list[dict]:
    """Compile checks only for keys whose join comparison is known.

    ``source_rules`` holds, by column id, what the source reported to this build
    for ``columns_needing_rule``. The rule recorded on the model column is not
    used: it describes the database that schema discovery read, and the source
    may since point to another one.
    """
    rules = source_rules or {}
    checks = []
    for table, cid, peer, operand, needs_rule in _candidate_keys(shape, rendered_tables, join_ids):
        # The probe groups the key under its own collation; the join compares
        # under the collation the database resolves for both operands. Only a
        # reported database default on both sides names one comparison on
        # every connector; an unknown or missing value names none.
        if needs_rule and not rules.get(cid) == rules.get(peer) == _DATABASE_DEFAULT:
            continue
        relation = registered_relation(table.physical_name, identifier_node("k"))
        # Alias the actual equality operand so the existing integrity probe
        # groups and tests the coerced value, even for a CAST expression.
        projected = exp.select(operand.as_("join_value")).from_(relation)
        probe = build_key_integrity_probe_sql(
            f"({projected.sql(dialect='postgres')}) AS key_input", ["join_value"],
        )
        check = ("SELECT CASE WHEN duplicate_keys = 0 AND null_keys = 0 THEN 1 ELSE 0 END "
                 f"FROM ({probe}) AS counts")
        checks.append({"key": cid, "peer": peer, "sql": check})
    return checks


def unread_lookup_checks(shape: Any, rendered_tables: dict, join_ids: list[str] | None) -> list[dict]:
    """Checks for the joins a pocket's ``SELECT *`` leaves out because no field uses their table.

    The pocket proof counts every table a join can reach. A join the statement does
    not contain cannot have changed its rows, so its check is a constant.
    """
    read = {str(table_id) for table_id in rendered_tables or {}}
    if not read or join_ids is None:
        return []
    owner = {str(cid): str(column.get("model_table_id")) for cid, column in shape.columns_by_id.items()}
    every_table = dict.fromkeys(owner.values())
    every_join = [str(join.get("id")) for join in shape.join_rows or ()]
    return [
        {"key": cid, "peer": peer, "sql": "SELECT 1"}
        for _table, cid, peer, _operand, _rule in _candidate_keys(shape, every_table, every_join)
        if owner[cid] not in read and owner[peer] in read
    ]


def measured_pairs(binding: Any, run_id: Any) -> frozenset[tuple[str, str]]:
    if not run_id or not isinstance(binding, Mapping) or binding.get("join_key_run") != str(run_id):
        return frozenset()
    pairs = binding.get("unique_join_keys")
    if not isinstance(pairs, (list, tuple)):
        return frozenset()
    return frozenset(
        tuple(pair) for pair in pairs
        if isinstance(pair, (list, tuple)) and len(pair) == 2 and all(isinstance(x, str) and x for x in pair)
    )


@dataclass
class BuildJoinKeys:
    checks: list[dict] = field(default_factory=list)
    #: The moment the build's own reads are pinned to, when they are. The keys
    #: are measured at that same moment or not at all.
    read_as_of: SourceMoment | None = None
    _names: dict[str, tuple[str, str]] = field(default_factory=dict, init=False)
    _passed: set[tuple[str, str]] | None = field(default=None, init=False)

    @classmethod
    def from_predecessor(cls, pairs: frozenset[tuple[str, str]]) -> BuildJoinKeys:
        # Roll-up reads a locked generation with the identical population.
        result = cls()
        result._passed = set(pairs)
        return result

    def select(self, sql: str, connector: str = "postgresql") -> str:
        if not self.checks:
            return sql
        projections = []
        for check in self.checks:
            probe = (
                translate_canonical(check["sql"], connector) if self.read_as_of is None
                else translate_canonical_at(check["sql"], connector, self.read_as_of)
            )
            if probe is None:
                continue
            name = "jk_" + uuid4().hex
            self._names[name] = (check["key"], check["peer"])
            projections.append(f"({probe}) AS {quote_identifier(connector, name)}")
        if not projections:
            return sql
        return f"SELECT built.*, {', '.join(projections)} FROM ({sql}) AS built"

    def consume(self, row: dict) -> None:
        passed = set()
        for name, pair in self._names.items():
            if row.pop(name) == 1:
                passed.add(pair)
        if self._passed is None:
            self._passed = passed
        else:
            self._passed.intersection_update(passed)

    async def batches(self, batches, types: dict | None = None):
        async with aclosing(batches) as stream:
            async for batch in stream:
                if self._names:
                    for row in batch:
                        self.consume(row)
                    self._strip_types(types)
                yield batch
            self._strip_types(types)

    def _strip_types(self, types: dict | None) -> None:
        if types is not None:
            for name in self._names:
                types.pop(name, None)

    async def read_ctas(self, connection: Any, table: str, connector: str, db: Any) -> None:
        if not self._names:
            return
        from shared.source_executor import open_source_connection

        fields = []
        for name in self._names:
            ident = quote_identifier("postgresql", name)
            fields.append(f"MIN({ident}) AS {ident}")
        sql = f"SELECT {', '.join(fields)} FROM {quote_table_ref('postgresql', table)}"
        async with open_source_connection(connection, purpose="join_key_check", tenant_session=db) as sc:
            row = await sc.fetch_one(translate_canonical(sql, connector))
        if row:
            self.consume(dict(row))

    def stamp(self, binding: dict, run_id: Any, *, physical: bool = False) -> dict:
        if not self.checks and not self._passed:
            return binding
        return {
            **binding, "join_key_run": str(run_id),
            "unique_join_keys": [list(pair) for pair in sorted(self._passed or ())],
            "join_key_columns": list(self._names) if physical else [],
        }
