"""Emit a LookML model and explores from a Tessallite join graph."""
from __future__ import annotations

from typing import Any

from shared.semantic.graph_order import fact_anchor_violation, is_fact_table
from shared.semantic.join_keyword import (
    FULL_TOKENS,
    INNER_TOKENS,
    LEFT_TOKENS,
    edge_cardinality,
    is_orientation_declared,
    normalise_token,
)

from .common import explicitly_hidden_column, lookml_identifier, lookml_string


class ModelEmissionError(ValueError):
    """Raised when an explore cannot preserve declared join semantics."""


def _is_fact(table: dict[str, Any]) -> bool:
    """Bug-9110: defer to the ONE canonical fact predicate.

    This site used to test ``.lower() in {"fact", "center"}``. It was both
    case-INsensitive (where the canonical rule, matching the storage layer's
    partial unique index, is case-SENSITIVE) and carried a phantom ``"center"``
    alias that no producer in this repo emits — so a LookML explore could be
    anchored on a table the read path does not consider the fact table.
    """
    return is_fact_table(table)


def _column_map(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(column["id"]): column for column in snapshot["columns"]}


# --- LookML `relationship:` -- derived from cardinality + traversal -------
#
# ``Join.cardinality`` is declared by the modeller relative to their OWN
# ``left_table_id`` -> ``right_table_id`` (shared/db/models.py:1477-1491,
# shared/semantic/join_keyword.py). LookML's ``relationship:`` instead states
# the FROM view (already in the explore) TO the newly joined view: e.g.
# ``relationship: many_to_one`` means many rows of the FROM view match one
# row of the joined (TO) view. Those two orderings agree only when this
# traversal reaches the join from its declared LEFT endpoint (``forward``:
# FROM == left_table_id, TO == right_table_id). When the traversal instead
# reaches it from the declared RIGHT endpoint (FROM == right_table_id, TO ==
# left_table_id), the declared cardinality is read backwards from what
# LookML needs and MUST be inverted -- Bug-8641. Getting the flip condition
# backwards is exactly as wrong as never flipping: a forward many_to_one
# must stay many_to_one, and a reverse many_to_one must become one_to_many.
# one_to_one and many_to_many are symmetric and never invert.
_RELATIONSHIP_MAP: dict[str, str] = {
    "one_to_one": "one_to_one",
    "one_to_many": "one_to_many",
    "many_to_one": "many_to_one",
    "many_to_many": "many_to_many",
}
_RELATIONSHIP_INVERTED: dict[str, str] = {
    "one_to_one": "one_to_one",
    "one_to_many": "many_to_one",
    "many_to_one": "one_to_many",
    "many_to_many": "many_to_many",
}
# No declared cardinality: a safe default, not a guess. ``_join_block``
# already requires the DESTINATION column to be a primary key, which pins
# the TO side of the relationship to "one" regardless of traversal
# direction; the FROM side is conservatively assumed to fan out. Bug-8654
# note (2) -- this is the one case direction does not change the answer.
_DEFAULT_RELATIONSHIP = "many_to_one"


def _lookml_relationship(join: dict[str, Any], *, forward: bool) -> str:
    cardinality = edge_cardinality(join)
    if cardinality is None:
        return _DEFAULT_RELATIONSHIP
    table = _RELATIONSHIP_MAP if forward else _RELATIONSHIP_INVERTED
    return table[cardinality]


# --- LookML `type:` -- derived from join_type + traversal ------------------
#
# LookML's ``type:`` supports only ``inner`` / ``left_outer`` / ``full_outer``
# / ``cross`` -- there is no ``right_outer``. ``left_outer`` always preserves
# whichever view the traversal already reached (FROM/current), never the
# newly joined destination; ``inner`` and ``full_outer`` are direction-
# symmetric. A Tessallite ``left``/``right`` join_type names which side IT
# preserves relative to the modeller's own left/right tables, which only
# renders as ``left_outer`` when the preserved side happens to be this
# traversal's FROM side. When the preserved side is the destination instead,
# LookML cannot state that in a single join's ``type`` (the explore would
# have to be re-based on the destination), so emission fails clearly rather
# than silently preserving the wrong side -- Bug-8654 note (1).
_JOIN_TYPE_LOOKML: dict[str, str] = {
    "inner": "inner",
    "full": "full_outer",
}
_DEFAULT_JOIN_TYPE_LOOKML = "left_outer"


def _lookml_join_type(join: dict[str, Any], *, forward: bool, destination_alias: str) -> str:
    raw_type = join.get("join_type")
    if not is_orientation_declared(raw_type):
        # Legacy/cardinality token or undeclared: the historical, un-flipped
        # LEFT JOIN rendering, direction-independent (join_keyword.py
        # invariant 4 -- changing this would silently move an existing
        # model's preserved relation).
        return _DEFAULT_JOIN_TYPE_LOOKML
    token = normalise_token(raw_type)
    if token in INNER_TOKENS:
        return _JOIN_TYPE_LOOKML["inner"]
    if token in FULL_TOKENS:
        return _JOIN_TYPE_LOOKML["full"]
    preserves_left = token in LEFT_TOKENS  # else it is a RIGHT_TOKENS member
    if preserves_left == forward:
        return _DEFAULT_JOIN_TYPE_LOOKML
    raise ModelEmissionError(
        f"Join to table {destination_alias!r} declares join_type {raw_type!r}, "
        "which preserves the newly joined view's rows -- LookML cannot "
        "express that as this join's type without making it the explore base"
    )


def _join_block(
    join: dict[str, Any],
    *,
    current_table_id: str,
    tables: dict[str, dict[str, Any]],
    columns: dict[str, dict[str, Any]],
    dimension_fields: dict[str, str],
) -> tuple[str, str]:
    if join.get("key_pairs") is not None:
        raise ModelEmissionError("LookML export cannot represent a relationship with compound or calculated keys.")
    left_id = str(join["left_table_id"])
    right_id = str(join["right_table_id"])
    if current_table_id == left_id:
        destination_id = right_id
        forward = True
    elif current_table_id == right_id:
        destination_id = left_id
        forward = False
    else:
        raise ModelEmissionError("Join traversal did not begin at an endpoint")
    left_column = columns[str(join["left_column_id"])]
    right_column = columns[str(join["right_column_id"])]
    for column in (left_column, right_column):
        if explicitly_hidden_column(column):
            raise ModelEmissionError(
                f"Relationship {tables[left_id].get('alias')!r} to "
                f"{tables[right_id].get('alias')!r} uses explicitly hidden "
                f"column {column.get('column_name')!r}. Unhide the column "
                "before exporting this relationship to LookML."
            )
    destination_column = right_column if destination_id == right_id else left_column
    if not destination_column.get("is_primary_key"):
        table_name = tables[destination_id].get("alias")
        raise ModelEmissionError(
            f"Join to table {table_name!r} requires a declared primary key "
            f"on column {destination_column.get('column_name')!r}"
        )
    left_field = dimension_fields.get(str(left_column["id"]))
    right_field = dimension_fields.get(str(right_column["id"]))
    if left_field is None or right_field is None:
        missing = left_column if left_field is None else right_column
        raise ModelEmissionError(
            f"Join column {missing.get('column_name')!r} must also be published "
            "as a Tessallite dimension"
        )
    destination_alias = str(tables[destination_id]["alias"])
    destination = lookml_identifier(destination_alias)
    left_table = lookml_identifier(str(tables[left_id]["alias"]))
    right_table = lookml_identifier(str(tables[right_id]["alias"]))
    join_type = _lookml_join_type(join, forward=forward, destination_alias=destination_alias)
    relationship = _lookml_relationship(join, forward=forward)
    block = "\n".join(
        [
            f"  join: {destination} {{",
            f"    type: {join_type}",
            f"    relationship: {relationship}",
            (
                f"    sql_on: ${{{left_table}.{left_field}}} = "
                f"${{{right_table}.{right_field}}} ;;"
            ),
            "  }",
        ]
    )
    return destination_id, block


def emit_model(
    snapshot: dict[str, Any],
    *,
    project_name: str,
    connection: str,
    warnings: list[str] | None = None,
) -> str:
    """Emit one explore per fact table.

    A query is answered inside the one fact group that owns its fact
    (constitution 4.1), so an explore joins only the tables its fact's group
    binds, along joins between them, and never enters another fact table:
    a modeller's link between two fact tables of one group needs each
    measure to keep its own grain, which one LookML explore cannot state
    (constitution 4.2). Group membership is the deployed declaration that
    publication validates (``fact_anchor_violation``); a snapshot that fails
    it is refused. A direct link between two fact tables, a table outside
    the fact's group, and a fact occurrence without exactly one owning group
    are reported in ``warnings``.
    """
    groups = snapshot.get("fact_groups") or []
    membership_error = fact_anchor_violation(snapshot["tables"], fact_groups=groups)
    if membership_error:
        raise ModelEmissionError(f"LookML export requires the deployed fact groups: {membership_error}")
    group_tables = [
        frozenset(str(binding["model_table_id"]) for binding in group.get("table_bindings") or [])
        for group in groups
    ]
    tables = {str(table["id"]): table for table in snapshot["tables"]}
    columns = _column_map(snapshot)
    dimension_fields = {
        str(dimension["source_column_id"]): lookml_identifier(str(dimension["name"]))
        for dimension in snapshot["dimensions"]
        if dimension.get("source_column_id") is not None and not dimension.get("is_invalid")
    }
    joins = snapshot["joins"]
    facts = sorted(
        (table for table in snapshot["tables"] if _is_fact(table)),
        key=lambda table: lookml_identifier(str(table["alias"])),
    )
    if not facts:
        raise ModelEmissionError("Model has no fact or center table to emit as an explore")
    lines = [
        f"connection: {lookml_string(connection)}",
        "",
        'include: "/views/*.view.lkml"',
        "",
    ]
    for fact in facts:
        fact_id = str(fact["id"])
        explore_name = lookml_identifier(str(fact["alias"]))
        owners = [members for members in group_tables if fact_id in members]
        if len(owners) != 1:
            # Only an alias occurrence of a fact can get here: publication
            # gives every canonical fact exactly one group.
            if warnings is not None:
                warnings.append(
                    f"Skipped explore {explore_name!r}; its fact table is bound to "
                    f"{len(owners)} fact groups, and an explore needs exactly one "
                    "owning group to answer its queries."
                )
            continue
        group_members = owners[0]
        lines.append(f"explore: {explore_name} {{")
        if fact.get("display_name"):
            lines.append(f"  label: {lookml_string(str(fact['display_name']))}")
        visited = {fact_id}
        frontier = [fact_id]
        blocks: list[str] = []
        while frontier:
            current_id = frontier.pop(0)
            for join in joins:
                endpoint_ids = {str(join["left_table_id"]), str(join["right_table_id"])}
                if current_id not in endpoint_ids:
                    continue
                destination_id = next(iter(endpoint_ids - {current_id}), current_id)
                if destination_id in visited:
                    continue
                if _is_fact(tables[destination_id]):
                    if warnings is not None and current_id == fact_id:
                        linked = sorted(str(tables[table_id]["alias"]) for table_id in endpoint_ids)
                        warnings.append(
                            f"Did not join fact tables {linked[0]!r} and {linked[1]!r}; "
                            "each has its own explore because one LookML explore "
                            "cannot keep each fact's grain."
                        )
                    continue
                if destination_id not in group_members:
                    if warnings is not None:
                        warnings.append(
                            f"Did not join table {str(tables[destination_id]['alias'])!r} to "
                            f"explore {explore_name!r}; it is outside the fact group of "
                            f"{str(fact['alias'])!r}, which cannot answer its fields."
                        )
                    continue
                destination_id, block = _join_block(
                    join,
                    current_table_id=current_id,
                    tables=tables,
                    columns=columns,
                    dimension_fields=dimension_fields,
                )
                visited.add(destination_id)
                frontier.append(destination_id)
                blocks.append(block)
        if blocks:
            lines.append("")
            lines.extend(blocks)
        lines.extend(["}", ""])
    return "\n".join(lines)
