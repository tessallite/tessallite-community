"""Order evidence for a Named Query's stored result."""
from __future__ import annotations

from typing import Any

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.lineage import lineage
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

from shared.connector_qualify import identifier_node
from shared.schemas.connection_type import normalize_connection_type
from shared.sqlglot_compat import SingleStatementError, parse_single_statement
from shared.type_family import parse_scalar_type


_NON_COLLATABLE_ORDER_TYPES = (
    exp.DataType.NUMERIC_TYPES | exp.DataType.TEMPORAL_TYPES | {exp.DType.BOOLEAN, exp.DType.UUID}
)


def _source_order_column(tree: exp.Select, name: str, dialect: str) -> dict | None:
    """Find the physical origin of a pass-through order key."""
    try:
        node = lineage(
            exp.Column(this=identifier_node(name, strip_existing=False)),
            tree, dialect=dialect, trim_selects=False,
        )
    except (SqlglotError, ValueError):
        return None
    if not node.downstream:
        return None
    while len(node.downstream) == 1:
        column = node.expression.unalias()
        if (
            not isinstance(column, exp.Column)
            or not column.table
            or len(column.parts) != 2
            or not isinstance(column.this, exp.Identifier)
        ):
            return None
        node = node.downstream[0]
    if node.downstream or not isinstance(node.expression, exp.Table):
        return None
    table = node.expression
    if not table.db or not all(isinstance(part, exp.Identifier) for part in table.parts):
        return None
    if table.catalog and dialect != "bigquery":
        return None
    return {
        "schema": f"{table.catalog}.{table.db}" if table.catalog else table.db,
        "table": table.name,
        "column": column.name,
    }


def named_query_order_is_required(
    definition_sql: str, *, statement: exp.Expression | None = None,
) -> bool:
    """Require evidence if the deployed definition is ordered or unreadable."""
    tree = statement
    if tree is None:
        try:
            tree = parse_single_statement(definition_sql, read="postgres")
        except (SqlglotError, SingleStatementError):
            return True
    query = tree.unnest()
    return not isinstance(query, exp.Query) or query.args.get("order") is not None


def ordered_output_name(key: exp.Expression, names: list[str]) -> str | None:
    """Resolve a direct ORDER BY reference in this SELECT's output scope."""
    if isinstance(key, exp.Literal) and key.is_int and 1 <= int(key.this) <= len(names):
        return names[int(key.this) - 1]
    if isinstance(key, exp.Column) and not key.table and key.name in names:
        return key.name
    return None


def projected_result_order(select_sql: str, *, dialect: str) -> list[dict] | None:
    """Describe a compiled order reproducible using the stored output columns.

    Resolve ORDER BY positions and output names in the compiled SELECT's own
    dialect. An expression or input column without a proved output column
    cannot be reconstructed from the materialised table.
    """
    tree = normalize_identifiers(parse_single_statement(select_sql, read=dialect), dialect=dialect)
    order = tree.args.get("order")
    if not isinstance(tree, exp.Select) or not order or tree.is_star:
        return None
    names = [item.output_name for item in tree.expressions]
    order_keys = []
    for term in order.expressions:
        if not isinstance(term, exp.Ordered) or term.args.get("with_fill"):
            return None
        key = term.this
        name = ordered_output_name(key, names)
        if name is None and isinstance(key, exp.Column):
            matches = [item.output_name for item in tree.expressions if item.unalias() == key]
            name = matches[0] if len(matches) == 1 else ""
        if not name or names.count(name) != 1:
            return None
        order_keys.append({
            "column": name,
            "descending": bool(term.args.get("desc")),
            "nulls_first": bool(term.args.get("nulls_first")),
            "source_column": _source_order_column(tree, name, dialect),
        })
    return order_keys or None


async def stored_result_order(
    manifest: dict, *, connection: Any, schema: str, table: str, tenant_session: Any,
    historical: bool = False, previous_collations: dict[str, str] | None = None,
    verified_collations: dict[str, str] | None = None,
) -> exp.Order | None:
    """Consume this build's order evidence and certify any text comparisons.

    Evidence is produced only by same-database CTAS. Connection parity alone
    cannot prove two columns on that connection use the same collation.
    """
    from shared.source_introspection import discover_column_collations

    entries = manifest.get("result_order")
    columns = manifest.get("columns")
    if not isinstance(entries, list) or not entries or not isinstance(columns, list):
        return None
    types = {column["physical_column"]: column.get("output_type") for column in columns
             if isinstance(column, dict) and isinstance(column.get("physical_column"), str)}
    if len(types) != len(columns):
        return None
    terms = []
    text_keys = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        name = entry.get("column")
        descending = entry.get("descending")
        nulls_first = entry.get("nulls_first")
        if not isinstance(name, str) or name not in types:
            return None
        if not isinstance(descending, bool) or not isinstance(nulls_first, bool):
            return None
        output_type = types[name]
        data_type = parse_scalar_type(output_type) if isinstance(output_type, str) and output_type.strip() else None
        if data_type is None:
            return None
        if data_type.this in exp.DataType.TEXT_TYPES:
            origin = entry.get("source_column")
            if not isinstance(origin, dict) or not all(
                isinstance(origin.get(key), str) and origin[key]
                for key in ("schema", "table", "column")
            ):
                return None
            text_keys[name] = origin
        elif data_type.this not in _NON_COLLATABLE_ORDER_TYPES:
            return None
        terms.append(exp.Ordered(
            this=exp.Column(this=identifier_node(name, strip_existing=False)),
            desc=descending,
            nulls_first=nulls_first,
        ))
    connector = normalize_connection_type(connection.connection_type)
    if text_keys:
        by_column = {entry["column"]: entry.get("verified_collation") for entry in entries}
        if historical and isinstance(previous_collations, dict):
            by_column.update(previous_collations)
        if historical and all(_known_collation(by_column[name], connector) for name in text_keys):
            return exp.Order(expressions=terms)
        # Older manifests contain the physical order keys without a recorded
        # collation verdict. A source update retains the previous generation's
        # table until its replacement publishes, so verify it from the same
        # catalogues the live stored route uses.
        collations = {}
        locations = {(schema, table)}
        locations.update((origin["schema"], origin["table"]) for origin in text_keys.values())
        try:
            for location in locations:
                collations[location] = await discover_column_collations(
                    connection, schema=location[0], table=location[1], tenant_session=tenant_session,
                )
        except Exception:
            return None
        for name, origin in text_keys.items():
            source_collation = collations[origin["schema"], origin["table"]].get(origin["column"])
            if (
                not _known_collation(source_collation, connector)
                or source_collation != collations[schema, table].get(name)
            ):
                return None
            if verified_collations is not None:
                verified_collations[name] = source_collation
    return exp.Order(expressions=terms)


def _known_collation(value: Any, connector: str) -> bool:
    # PostgreSQL reports unqualified collation names; only the database
    # default proves the same identity for both columns.
    return (
        isinstance(value, str) and value not in ("", "__unknown__")
        and (connector != "postgresql" or value == "__database_default__")
    )
