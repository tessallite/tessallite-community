"""Resolve one model relationship predicate from its declared operand identities."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from pydantic import TypeAdapter
from sqlglot import exp
from sqlglot.errors import SqlglotError

from shared.connector_qualify import column_node, join_on
from shared.semantic.join_keyword import join_keyword
from shared.schemas.domains.aggregates_security import JoinKeyOperand, JoinKeyPair
from shared.semantic.model_table_alias import validate_alias_identity
from shared.semantic.expression_functions import parse_scalar_expression
from shared.semantic.uda_validation import validate_uda_expression


_KEY_PAIRS = TypeAdapter(list[JoinKeyPair])


def row_value(row: Any, name: str) -> Any:
    return row.get(name) if isinstance(row, dict) else getattr(row, name, None)


def join_key_pairs(join: Any) -> list[JoinKeyPair]:
    pairs = row_value(join, "key_pairs")
    if pairs is None:
        pairs = [{
            "left": {"kind": "physical", "id": row_value(join, "left_column_id")},
            "right": {"kind": "physical", "id": row_value(join, "right_column_id")},
        }]
    elif row_value(join, "left_column_id") is not None or row_value(join, "right_column_id") is not None:
        raise ValueError("A relationship carries two join predicate definitions.")
    parsed = _KEY_PAIRS.validate_python(pairs)
    identity = {(pair.left.kind, pair.left.id, pair.right.kind, pair.right.id) for pair in parsed}
    if not 1 <= len(parsed) <= 32 or len(identity) != len(parsed):
        raise ValueError("A relationship needs one to 32 distinct key pairs.")
    return parsed


def compound_join_references(join: Any) -> tuple[JoinKeyOperand, ...]:
    return tuple(operand for pair in join_key_pairs(join) for operand in (pair.left, pair.right)) if (
        row_value(join, "key_pairs") is not None
    ) else ()


def relationship_identity(join: Any) -> tuple:
    """A relationship's direction-free identity: its two occurrences, surviving rows and key pairs.

    Two declarations with the same identity are the same relationship, whichever
    way they are drawn and in whatever order their key pairs are listed.
    """
    left, right = str(row_value(join, "left_table_id")), str(row_value(join, "right_table_id"))
    if left == right:
        raise ValueError("A join must connect two different table occurrences.")
    flipped = right < left
    keys = frozenset(
        (pair.right.kind, str(pair.right.id), pair.left.kind, str(pair.left.id)) if flipped
        else (pair.left.kind, str(pair.left.id), pair.right.kind, str(pair.right.id))
        for pair in join_key_pairs(join)
    )
    return (right, left) if flipped else (left, right), join_keyword(row_value(join, "join_type"), flipped=flipped), keys


def refuse_duplicate_relationships(joins: Any) -> None:
    """Raise when a relationship is a self join or repeats another relationship."""
    seen: dict[tuple, Any] = {}
    for join in joins:
        try:
            identity = relationship_identity(join)
        except ValueError as exc:
            raise ValueError(f"Join {row_value(join, 'id')}: {exc}") from exc
        if identity in seen:
            raise ValueError(
                f"Join {row_value(join, 'id')} repeats join {row_value(seen[identity], 'id')}; "
                "this join is already defined in the model."
            )
        seen[identity] = join


def refuse_duplicate_relationship(candidate: Any, others: Any) -> None:
    """Raise when *candidate* is invalid or repeats another relationship.

    Unreadable rows in *others* are skipped so model validation reports them
    separately without blocking an unrelated edit or preview.
    """
    identity = relationship_identity(candidate)
    candidate_id = row_value(candidate, "id")
    for existing in others:
        existing_id = row_value(existing, "id")
        if candidate_id is not None and existing_id is not None and str(existing_id) == str(candidate_id):
            continue
        try:
            duplicate = relationship_identity(existing) == identity
        except ValueError:
            continue
        if duplicate:
            raise ValueError("This join is already defined in the model.")


@dataclass(frozen=True)
class JoinOperand:
    id: Any
    name: str
    data_type: str | None
    expression: str | None = None
    referenced_column_ids: tuple[str, ...] = ()

    def node(self, alias: str, *, strip_existing: bool = False) -> exp.Expression:
        """The operand under ``alias``. Its name is a stored or parsed column name, kept exactly."""
        if self.expression is None:
            return column_node(alias, self.name, strip_existing=strip_existing)
        return parse_scalar_expression(self.expression).transform(
            lambda node: column_node(alias, node.name, strip_existing=strip_existing)
            if isinstance(node, exp.Column) else node,
        )


class JoinPredicateGraph:
    """The columns and expressions from one scoped definition graph."""

    def __init__(self, tables=(), columns=(), attributes=()):
        def index(rows):
            return {str(row_value(row, "id")): SimpleNamespace(**row) if isinstance(row, dict) else row for row in rows}

        self.tables = index(tables)
        self.columns = index(columns)
        self.attributes = index(attributes)

    def _resolve(self, reference: JoinKeyOperand, table_id: Any) -> JoinOperand:
        target = str(table_id)
        if reference.kind == "physical":
            column = self.columns.get(str(reference.id))
            if column is None or str(row_value(column, "model_table_id")) != target:
                raise ValueError("A join key column does not belong to its table occurrence.")
            if row_value(column, "drift_removed"):
                raise ValueError("A join key column has been removed from its source table.")
            return JoinOperand(reference.id, row_value(column, "column_name"), row_value(column, "data_type"),
                               referenced_column_ids=(str(reference.id),))

        table = self.tables.get(target)
        attribute = self.attributes.get(str(reference.id))
        owner = row_value(table, "alias_of_table_id") or table_id
        owner_table = self.tables.get(str(owner))
        if table is not owner_table:
            validate_alias_identity(table, owner_table)
        if attribute is None or owner_table is None or str(row_value(attribute, "table_id")) != str(owner):
            raise ValueError("A calculated join key does not belong to its table.")
        if not row_value(attribute, "validated") or row_value(attribute, "validation_error"):
            raise ValueError("A calculated join key must be valid before it can be used.")
        columns = {
            row_value(row, "column_name").lower(): row
            for row in self.columns.values()
            if str(row_value(row, "model_table_id")) == str(owner) and not row_value(row, "drift_removed")
        }
        siblings = [
            row for row in self.attributes.values() if str(row_value(row, "table_id")) == str(owner)
        ]
        try:
            result = validate_uda_expression(attribute, table=owner_table, siblings=siblings, columns_by_name=columns)
        except (AttributeError, SqlglotError) as exc:
            raise ValueError("A calculated join key has an invalid expression definition.") from exc
        if result.depends_on_invalid_attribute or not result.referenced_column_ids:
            raise ValueError("A calculated join key must read a valid column of its table.")
        return JoinOperand(
            reference.id, row_value(attribute, "name"), row_value(attribute, "output_data_type"),
            result.expanded_expression, tuple(str(column_id) for column_id in result.referenced_column_ids),
        )

    def resolve(self, join: Any) -> list[tuple[JoinOperand, JoinOperand]]:
        return [
            (self._resolve(pair.left, row_value(join, "left_table_id")),
             self._resolve(pair.right, row_value(join, "right_table_id")))
            for pair in join_key_pairs(join)
        ]

    def source_columns(self, join: Any) -> list[tuple[str, bool, Any]]:
        """Every registered column a predicate reads, as (side, read by a calculated key, column)."""
        return [
            (side, operand.expression is not None, self.columns[column_id])
            for left, right in self.resolve(join)
            for side, operand in (("left", left), ("right", right))
            for column_id in operand.referenced_column_ids
        ]


def join_predicate(
    pairs: list[tuple[JoinOperand, JoinOperand]], left_alias: str, right_alias: str,
    *, strip_existing: bool = False,
) -> exp.Expression:
    return exp.and_(*(
        join_on(
            left.node(left_alias, strip_existing=strip_existing), left.data_type,
            right.node(right_alias, strip_existing=strip_existing), right.data_type,
        )
        for left, right in pairs
    ))


def compound_key_declares_uniqueness(pairs, declared: set[str], *, side: int) -> bool:
    physical = set()
    for left, right in pairs or ():
        left_node, right_node = left.node("jl"), right.node("jr")
        equality = join_on(left_node, left.data_type, right_node, right.data_type)
        operand, compared = (left, equality.this) if side == 0 else (right, equality.expression)
        if operand.expression is None and isinstance(compared, exp.Column):
            physical.add(str(operand.id))
    return bool(declared) and declared <= physical


def joined_key_is_declared(join: Any, declared: Iterable[Any], *, side: int, resolved_pairs=None) -> bool:
    """Whether one side's join columns hold the WHOLE declared primary key of its table.

    Bug-8668. ``ModelColumn.is_primary_key`` is stamped on every column of a
    composite key, so one flagged column does not identify at most one row:
    joining on one half of ``(product_id, variant_code)`` matches N rows.
    ``declared`` holds the table's key column ids and ``side`` is 0 for the
    left table, 1 for the right. A table with no declared key proves nothing.
    """
    declared = {str(column_id) for column_id in declared}
    if row_value(join, "key_pairs") is not None:
        return compound_key_declares_uniqueness(resolved_pairs, declared, side=side)
    return declared == {str(row_value(join, "right_column_id" if side else "left_column_id"))}
