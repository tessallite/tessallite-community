"""Canonical enumeration order for a model's physical graph (Bug-8605).

Why this module exists
----------------------
Several builders turn a model's ``ModelTable`` / ``Join`` / ``ModelColumn`` rows
into physical SQL, and every one of them makes at least one **positional**
decision:

* the FROM/JOIN **anchor** — ``facts[0] if facts else <first table>`` for
  incomplete drafts and legacy rows;
* the **BFS expansion order**, which decides both the ``t1/t2/...`` alias
  numbering and, when a join graph has two equally short paths between the
  anchor and a needed table, *which intermediate tables end up in the FROM
  clause at all*;
* the **projection alias** a pocket CTAS materialises when two tables carry the
  same column name — first arrival keeps the plain name, later ones get an
  alias prefix, and those names are the pocket's contract with every query
  written against it.

Those decisions were being made over the result of a ``select(...)`` carrying
no ``ORDER BY``. SQL does not promise an order for such a read, and PostgreSQL
genuinely varies it: round-3 review measured an index scan returning
``dim_customer`` first and a sequential scan of the same rows returning
``dim_region`` first, with a routine ``VACUUM FULL`` making the second order
permanent. Because a LEFT JOIN preserves the BASE relation's rows, the anchor
flip changed the materialised totals of an entirely unedited model —
``COUNT(*)=2, SUM=350.00`` versus ``COUNT(*)=1, SUM=100.00``.

The deployed-definition closure (Bug-8250) structurally cannot catch this: it
compares row SETS between the live graph and the deployed snapshot, and this is
a property of the ORDER of the read that produced them. Every row is identical
on both sides, so no drift is reported and the artifact is stamped
version-compatible.

The rule
--------
**Canonical order is ``id``.** Tables and joins sort by ``id``; columns sort by
``(model_table_id, id)`` so a table's columns stay grouped.

**For a legacy one-fact model, the anchor is its fact table; otherwise this
legacy helper returns the first fact or table in canonical order.** A
multi-fact deployed model declares FactGroup membership, while the actual
starting table remains a query-planning concern. This helper is only a
model-wide fallback for drafts, legacy rows, and diagnostics; publication
validation separately requires every canonical fact to have one owner.

Why ``id`` and not ``(created_at, id)``
---------------------------------------
The first version of this module ordered by ``(created_at, id)``, to match the
order ``shared/model_snapshot/serialiser.py`` writes rows into the deployed
snapshot. Round-1 deep review disproved that by execution on PostgreSQL 15, and
the reasoning is worth keeping because it is the trap any future change here
will fall into:

``rehydrate_into_live`` (revert-to-version, and project import) DELETEs every
``ModelTable``/``Join`` row and re-INSERTs it from the snapshot.
``_strip_pk_and_uuids`` carries the ``id`` through verbatim, but the snapshot
row bodies do not contain ``created_at`` — the serialiser excludes it — so the
re-inserted rows fall back to ``server_default=func.now()``. PostgreSQL's
``now()`` is the TRANSACTION timestamp, so every re-inserted row gets the SAME
value and any ``created_at`` ordering collapses. Measured: a model authored as
``dim_customer -> dim_region -> dim_product`` came back as
``dim_region -> dim_product -> dim_customer``. The revert then points
``deployed_version_id`` at the OLD, unchanged snapshot, so the router keeps
anchoring on ``dim_customer`` while every CTAS rebuilt from live rows anchors on
``dim_region`` — and ``compare_closures`` reports nothing, because ``created_at``
is not a field the snapshot carries and therefore not a field it can compare.

``id`` has none of that exposure. It is present on live rows, carried verbatim
in the snapshot, preserved verbatim by rehydration, and immutable for the life
of a row. The live graph, the deployed snapshot and a rehydrated live graph
therefore enumerate identically **by construction**, with no dependence on a
field that gets dropped or regenerated. The ordering is arbitrary from a
business point of view — so was creation order — and the fallback remains only
for incomplete drafts and legacy rows; deployable models with canonical facts
must declare complete FactGroup ownership.

A consequence worth stating: because ``id`` is a random UUID, a table added to
an incomplete zero-fact draft CAN sort ahead of the existing ones and take the
legacy fallback anchor. Drafts may remain incomplete; publication still
validates canonical fact ownership before deployment or import.

Two layers, on purpose
----------------------
1. ``select_model_tables`` / ``select_model_joins`` and the ``order_model_*``
   helpers build the read WITH the ``ORDER BY`` already attached, so the
   database returns canonical order and no caller has to remember to sort.
2. ``canonical_table_order`` / ``canonical_join_order`` /
   ``canonical_column_order`` / ``pick_anchor_table`` re-sort in Python, so the
   choice is a pure function of the ROWS and does not depend on how they were
   obtained — an unordered read, a process cache, a snapshot-hydrated graph, or
   a future caller that forgets layer 1.

Layer 2 sorts UNCONDITIONALLY. The earlier version skipped the sort when a row
lacked ``created_at``, which is the snapshot-hydrated shape; that special case
is gone along with the key that needed it, so there is no shape in which this
module quietly stops applying.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Iterable, TypeVar

from sqlalchemy import Select, select

from shared.db.models import Join, ModelColumn, ModelTable

__all__ = [
    "CANONICAL_ORDER_DESCRIPTION",
    "FACT_TABLE_TYPE",
    "MODEL_COLUMN_ORDER",
    "MODEL_JOIN_ORDER",
    "MODEL_TABLE_ORDER",
    "anchor_is_by_convention",
    "canonical_column_order",
    "canonical_join_order",
    "canonical_table_order",
    "fact_anchor_violation",
    "fact_group_health_violation",
    "is_fact_table",
    "order_model_columns",
    "order_model_joins",
    "order_model_tables",
    "pick_anchor_table",
    "select_model_joins",
    "select_model_tables",
]

CANONICAL_ORDER_DESCRIPTION = "id"

#: The canonical ORDER BY columns, exported so a producer that cannot use the
#: ``order_model_*`` helpers (the snapshot serialiser builds its statements
#: differently) still spells the key in exactly ONE place. Round-3 review
#: caught the serialiser copying ``.order_by(ModelTable.id)`` inline: the key
#: had then moved once already in this lane, and a copy is what lets the
#: producer and the builders silently drift apart again.
MODEL_TABLE_ORDER = (ModelTable.id,)
MODEL_JOIN_ORDER = (Join.id,)
MODEL_COLUMN_ORDER = (ModelColumn.model_table_id, ModelColumn.id)

#: The canonical stored table-type value used by publication and serving.
FACT_TABLE_TYPE = "fact"

_T = TypeVar("_T")


def is_fact_table(row: Any) -> bool:
    """Is this row the model's fact table?

    ONE fact test for the whole codebase, for the same reason there is one
    ordering rule. Round-2 review found the two drifting apart within a single
    commit: ``pick_anchor_table`` was made case-sensitive to match the read
    path while ``definition_closure._fact_anchor_additions`` still lowercased,
    so a table stored as ``"Fact"`` was a fact table to the drift guard and NOT
    a fact table to the anchor rule. The guard then skipped a live-only
    addition that provably DID take the anchor — Bug-8600's fail-open,
    re-opened by a fix.

    Compared case-SENSITIVELY, matching the canonical stored table-type value.
    A looser match here would let this module call a row the fact table when
    the storage layer, ``source_sql`` and ``table_resolution`` all do not.

    Accepts an ORM row or a snapshot dict, because the drift closure compares
    serialised dicts while the builders hold ORM instances.
    """
    if isinstance(row, Mapping):
        value = row.get("table_type")
    else:
        value = getattr(row, "table_type", None)
    return value == FACT_TABLE_TYPE


def _row_value(row: Any, field: str, default: Any = None) -> Any:
    """Read a field from either a snapshot mapping or an ORM row."""
    if isinstance(row, Mapping):
        return row.get(field, default)
    return getattr(row, field, default)


def _id_value(value: Any) -> str | None:
    return None if value is None else str(value)


def _row_id(row: Any) -> str | None:
    return _id_value(_row_value(row, "id"))


def _row_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [value]
    return list(value)


def _row_name(row: Any) -> str:
    return str(
        _row_value(row, "physical_name")
        or _row_value(row, "alias")
        or _row_value(row, "name")
        or "?"
    )


def fact_anchor_violation(
    tables: Iterable[Any],
    *,
    fact_groups: Iterable[Any] = (),
) -> str | None:
    """Return a publication-time error for invalid fact ownership or aliases.

    FactGroup membership is deliberately a declaration of table occurrences,
    not a runtime starting-table choice.  Every canonical fact occurrence must
    have exactly one owning group.  A group may contain several canonical
    facts, while an explicit alias occurrence may be bound to a different
    group.  Repeating one canonical family inside a group is rejected because
    no qualified semantic identity exists in this lane to distinguish it.

    The function accepts ORM rows and snapshot mappings so deploy, import and
    restore share one fail-closed validator.
    """
    rows = _row_list(tables)
    row_by_id: dict[str, Any] = {}
    for row in rows:
        row_id = _row_id(row)
        if row_id is None:
            return "every ModelTable must carry a stable id."
        if row_id in row_by_id:
            return f"ModelTable {row_id} is declared more than once."
        row_by_id[row_id] = row

    table_model_ids = {
        str(value)
        for row in rows
        if (value := _row_value(row, "model_id")) is not None
    }
    if len(table_model_ids) > 1:
        return "ModelTables must belong to one model snapshot."

    # Validate the one permitted alias hop before checking fact ownership.
    # Missing targets intentionally produce only an in-snapshot error: callers
    # must not disclose whether a foreign tenant/model row exists.
    for row_id, row in row_by_id.items():
        parent_id = _id_value(_row_value(row, "alias_of_table_id"))
        if parent_id is None:
            continue
        parent = row_by_id.get(parent_id)
        if parent is None:
            return f"ModelTable {row_id} references a missing canonical table."
        if _row_value(parent, "alias_of_table_id") is not None:
            return f"ModelTable {row_id} cannot reference an alias table."
        for field, label in (
            ("model_id", "model"),
            ("source_id", "source"),
            ("physical_name", "physical table"),
            ("table_type", "table type"),
        ):
            if _row_value(row, field) is None or _row_value(parent, field) is None:
                return (
                    f"ModelTable {row_id} and its canonical table require "
                    f"{label} identity."
                )
            if _row_value(row, field) != _row_value(parent, field):
                return (
                    f"ModelTable {row_id} does not match its canonical table "
                    f"for {label}."
                )

    facts = [
        row
        for row in rows
        if is_fact_table(row)
        and _row_value(row, "alias_of_table_id") is None
    ]
    if not facts:
        return None
    fact_ids = {_row_id(row) for row in facts}

    groups = _row_list(fact_groups)
    if not groups:
        return "every canonical fact occurrence must have exactly one FactGroup owner."

    seen_group_ids: set[str] = set()
    membership: dict[str, list[str]] = {}
    for group in groups:
        group_id = _row_id(group)
        if group_id is None:
            return "every FactGroup must carry a stable id."
        if group_id in seen_group_ids:
            return f"FactGroup {group_id} is declared more than once."
        seen_group_ids.add(group_id)
        group_model_id = _row_value(group, "model_id")
        if (
            group_model_id is not None
            and table_model_ids
            and str(group_model_id) not in table_model_ids
        ):
            return f"FactGroup {group_id} belongs to another model snapshot."

        bindings = _row_list(_row_value(group, "table_bindings"))
        bound_ids: set[str] = set()
        fact_family_ids: set[str] = set()
        for binding in bindings:
            bound_id = _id_value(_row_value(binding, "model_table_id"))
            if bound_id is None or bound_id not in row_by_id:
                return (
                    f"FactGroup {group_id} has a table binding outside this "
                    "model snapshot."
                )
            if bound_id in bound_ids:
                return f"FactGroup {group_id} repeats model_table_id {bound_id}."
            binding_group_id = _row_value(binding, "fact_group_id")
            if binding_group_id is not None and str(binding_group_id) != group_id:
                return f"FactGroup {group_id} has a binding with the wrong group id."
            bound_ids.add(bound_id)
            membership.setdefault(bound_id, []).append(group_id)
            row = row_by_id[bound_id]
            parent_id = _id_value(_row_value(row, "alias_of_table_id"))
            family_id = parent_id or bound_id
            # The unqualified-occurrence guard is specific to fact families.
            # A FactGroup may legitimately contain multiple dimension
            # occurrences (including aliases) because those occurrences are
            # resolved by the existing requested-field and Join authorities.
            # There is no approved qualified semantic identity for repeating a
            # canonical fact in one group, so reject only that family here.
            if family_id in fact_ids and family_id in fact_family_ids:
                return (
                    f"FactGroup {group_id} contains more than one occurrence "
                    f"of canonical table {family_id}."
                )
            if family_id in fact_ids:
                fact_family_ids.add(family_id)

    for fact_id in sorted(fact_ids):
        owners = membership.get(fact_id, [])
        if len(owners) != 1:
            return (
                f"canonical fact {fact_id} must have exactly one FactGroup "
                f"owner; found {len(owners)}."
            )
    return None


def unjoined_alias_violation(tables: Iterable[Any], joins: Iterable[Any]) -> str | None:
    """Each dimension alias needs a join to its own registered occurrence."""
    joined_ids = set()
    for join in joins:
        left = _id_value(_row_value(join, "left_table_id"))
        right = _id_value(_row_value(join, "right_table_id"))
        if left and right and left != right:
            joined_ids.update((left, right))
    for table in tables:
        if _row_value(table, "alias_of_table_id") is not None and _row_id(table) not in joined_ids:
            name = _row_value(table, "alias") or _row_name(table)
            return f"Dimension alias {name!r} has no join. Add a join to that occurrence."
    return None


def fact_group_health_violation(
    tables: Iterable[Any],
    *,
    fact_groups: Iterable[Any] = (),
    joins: Iterable[Any] = (),
    columns: Iterable[Any] = (),
) -> str | None:
    """Return a Model Health error for FactGroup ownership, connectivity, or alias drift.

    Ownership and alias identity reuse :func:`fact_anchor_violation`. A group
    with two or more members must be a single connected Join component; extra
    valid paths do not fail. Alias columns must match the canonical names and
    type families. Incomplete one-table drafts remain allowed.
    """
    error = fact_anchor_violation(tables, fact_groups=fact_groups)
    if error:
        return error

    rows = _row_list(tables)
    row_by_id = {
        row_id: row
        for row in rows
        if (row_id := _row_id(row)) is not None
    }
    join_rows = _row_list(joins)
    for group in _row_list(fact_groups):
        group_id = _row_id(group) or "?"
        bound_ids: list[str] = []
        seen_bound: set[str] = set()
        for binding in _row_list(_row_value(group, "table_bindings")):
            bound_id = _id_value(_row_value(binding, "model_table_id"))
            if bound_id is None or bound_id in seen_bound:
                continue
            seen_bound.add(bound_id)
            bound_ids.append(bound_id)
        if len(bound_ids) < 2:
            continue
        adjacency: dict[str, set[str]] = {table_id: set() for table_id in bound_ids}
        for join in join_rows:
            left = _id_value(_row_value(join, "left_table_id"))
            right = _id_value(_row_value(join, "right_table_id"))
            if left in adjacency and right in adjacency:
                adjacency[left].add(right)
                adjacency[right].add(left)
        start = bound_ids[0]
        reachable = {start}
        stack = [start]
        while stack:
            current = stack.pop()
            for neighbour in adjacency[current]:
                if neighbour not in reachable:
                    reachable.add(neighbour)
                    stack.append(neighbour)
        if reachable != set(bound_ids):
            return (
                f"FactGroup {group_id} has disconnected required occurrences."
            )

    column_rows = _row_list(columns)
    if not column_rows:
        return unjoined_alias_violation(rows, join_rows)
    columns_by_table: dict[str, list[Any]] = {}
    for column in column_rows:
        table_id = _id_value(_row_value(column, "model_table_id"))
        if table_id is None:
            continue
        columns_by_table.setdefault(table_id, []).append(column)

    from shared.semantic.model_table_alias import (
        ModelTableAliasError,
        validate_alias_columns,
    )

    for row_id, row in row_by_id.items():
        parent_id = _id_value(_row_value(row, "alias_of_table_id"))
        if parent_id is None or parent_id not in row_by_id:
            continue
        try:
            validate_alias_columns(
                columns_by_table.get(parent_id, ()),
                columns_by_table.get(row_id, ()),
            )
        except ModelTableAliasError as exc:
            return (
                f"ModelTable {row_id} inherited fields drifted from its "
                f"canonical table: {exc}"
            )
    return unjoined_alias_violation(rows, join_rows)


def order_model_tables(stmt: Select) -> Select:
    """Attach the canonical ``ORDER BY`` to a ``ModelTable`` select."""
    return stmt.order_by(*MODEL_TABLE_ORDER)


def order_model_joins(stmt: Select) -> Select:
    """Attach the canonical ``ORDER BY`` to a ``Join`` select."""
    return stmt.order_by(*MODEL_JOIN_ORDER)


def order_model_columns(stmt: Select) -> Select:
    """Attach the canonical ``ORDER BY`` to a ``ModelColumn`` select.

    Grouped by table first so a table's columns stay together, which is also
    how the snapshot serialiser writes them.
    """
    return stmt.order_by(*MODEL_COLUMN_ORDER)


def select_model_tables(model_id: Any) -> Select:
    """Canonically ordered read of a model's ``ModelTable`` rows."""
    return order_model_tables(
        select(ModelTable).where(ModelTable.model_id == model_id)
    )


def select_model_joins(model_id: Any) -> Select:
    """Canonically ordered read of a model's ``Join`` rows."""
    return order_model_joins(select(Join).where(Join.model_id == model_id))


def _id_key(row: Any) -> str:
    # ``str(id)`` rather than the raw value because snapshot-hydrated rows can
    # carry the id as text while live rows carry a UUID. Canonical UUID text
    # sorts identically to PostgreSQL's bytewise ``uuid`` ordering (lowercase
    # hex, dashes at fixed positions), so the Python sort and the SQL
    # ``ORDER BY`` agree.
    return str(getattr(row, "id", ""))


def canonical_table_order(tables: Iterable[_T]) -> list[_T]:
    """Return ``tables`` in canonical ``id`` order."""
    return sorted(tables, key=_id_key)


def canonical_join_order(joins: Iterable[_T]) -> list[_T]:
    """Return ``joins`` in canonical ``id`` order.

    Join order is load-bearing, not cosmetic: it drives BFS expansion, which
    fixes the ``t1/t2`` alias numbering and breaks ties between equally short
    anchor-to-table paths — and a different tie-break puts different
    intermediate tables in the FROM clause, changing row multiplicity.
    """
    return sorted(joins, key=_id_key)


def canonical_column_order(columns: Iterable[_T]) -> list[_T]:
    """Return ``columns`` in canonical ``(model_table_id, id)`` order.

    A pocket CTAS resolves duplicate column names by arrival position, and the
    resulting names are materialised into the pocket table, so an unordered
    read makes the pocket's column contract depend on the storage engine.
    """
    return sorted(
        columns,
        key=lambda c: (str(getattr(c, "model_table_id", "")), _id_key(c)),
    )


def pick_anchor_table(tables: Iterable[Any]) -> Any | None:
    """The model's FROM/JOIN anchor, as a pure function of the rows.

    The first fact table in canonical ``id`` order, otherwise the first table,
    for legacy one-fact models, incomplete drafts, and model-wide diagnostics.
    A deployed multi-fact caller must use its declared FactGroup membership
    and its planning contract instead of treating this model-wide helper as a
    group selector. Returns ``None`` for an empty input so callers can raise
    their own, context-specific error.
    """
    ordered = canonical_table_order(tables)
    if not ordered:
        return None
    for table in ordered:
        if is_fact_table(table):
            return table
    return ordered[0]


def anchor_is_by_convention(tables: Iterable[Any]) -> bool:
    """True when the anchor is a platform convention rather than a modelling act.

    An incomplete draft or legacy row set with no fact table and more than one
    table has no metadata that says which table the FROM clause should be built
    around, so the anchor is decided by ``pick_anchor_table``'s ordering rule.
    Drafts may retain this fallback; publication validation separately checks
    canonical fact ownership before a deploy/import boundary.
    """
    rows = list(tables)
    if len(rows) < 2:
        return False
    return not any(is_fact_table(t) for t in rows)
