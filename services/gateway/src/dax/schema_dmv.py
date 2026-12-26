"""Schema-rowset DMV statements: ``SELECT ... FROM $SYSTEM.<rowset>`` (Bug-10554).

Power BI Desktop's Analysis Services navigator reads the model with Execute
statements such as::

    select [MEASURE_UNIQUE_NAME], [MEASURE_CAPTION] from $system.mdschema_measures
    where [CUBE_NAME] = @CubeName and [MEASURE_IS_VISIBLE]

Each asks for the rows a Discover of that schema rowset returns. The gateway
answers it through its Discover handler, so the persona surface, the
restrictions and the row shapes are the Discover ones. This module only reads
the statement, turns it into that Discover request, and applies the column
list and the WHERE clause to the rows the Discover returns.

``$SYSTEM.TMSCHEMA_*`` statements have their own handler (Bug-5430).
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

from sqlglot import exp, parse_one
from sqlglot.errors import ParseError, TokenError

from src.dax.mdschema import _ROWSETS, _build_rowset_xml

# Clauses a schema-rowset statement may not carry: SSAS accepts only a column
# list, the rowset and a WHERE clause here.
_UNSUPPORTED_CLAUSES = ("joins", "group", "having", "order", "limit", "offset", "distinct", "with_")


@dataclass(frozen=True)
class DmvQuery:
    rowset: str
    columns: tuple[str, ...] | None  # None: every column (``SELECT *``)
    where: exp.Expression | None


def parse(statement: str | None) -> DmvQuery | None:
    """The schema-rowset query in ``statement``, or None when it is not one.

    Raises ``ValueError`` for a ``$SYSTEM`` schema-rowset statement that uses
    a construct this gateway does not answer, so it is refused, not guessed.
    """
    if not statement or "$system" not in statement.casefold():
        return None
    try:
        query = parse_one(statement, read="tsql")
    except (ParseError, TokenError):
        return None
    if not isinstance(query, exp.Select):
        return None
    from_clause = query.args.get("from_")
    table = from_clause.this if from_clause is not None else None
    if not isinstance(table, exp.Table) or (table.db or "").casefold() != "$system":
        return None
    rowset = table.name.upper()
    if rowset not in _ROWSETS:
        return None
    if any(query.args.get(clause) for clause in _UNSUPPORTED_CLAUSES):
        raise ValueError(
            f"This $SYSTEM.{rowset} statement uses a clause Tessallite does not answer; "
            "only a column list and a WHERE clause are supported."
        )
    known = {column["name"] for column in _ROWSETS[rowset]["columns"]}
    columns: list[str] = []
    for item in query.expressions:
        if isinstance(item, exp.Star):
            return DmvQuery(rowset, None, _where(query, rowset, known))
        if not isinstance(item, exp.Column) or item.name.upper() not in known:
            raise ValueError(f"$SYSTEM.{rowset} has no column {item.sql('tsql')}.")
        columns.append(item.name.upper())
    return DmvQuery(rowset, tuple(columns), _where(query, rowset, known))


def _where(query: exp.Select, rowset: str, known: set[str]) -> exp.Expression | None:
    where = query.args.get("where")
    if where is None:
        return None
    for column in where.find_all(exp.Column):
        if column.name.upper() not in known:
            raise ValueError(f"$SYSTEM.{rowset} has no column {column.sql('tsql')}.")
    return where.this


def discover_element(query: DmvQuery, catalog: str, params: dict[str, str]) -> ET.Element:
    """The Discover request whose rows the statement selects from.

    Equality conditions joined by AND become restrictions, as a client would
    send them in a Discover; the full WHERE clause is still applied to the rows.
    """
    discover = ET.Element("Discover")
    ET.SubElement(discover, "RequestType").text = query.rowset
    restriction_list = ET.SubElement(ET.SubElement(discover, "Restrictions"), "RestrictionList")
    for column, value in _equalities(query.where, params):
        ET.SubElement(restriction_list, column).text = value
    property_list = ET.SubElement(ET.SubElement(discover, "Properties"), "PropertyList")
    ET.SubElement(property_list, "Catalog").text = catalog
    return discover


def _equalities(node: exp.Expression | None, params: dict[str, str]) -> list[tuple[str, str]]:
    if isinstance(node, exp.Paren):
        return _equalities(node.this, params)
    if isinstance(node, exp.And):
        return _equalities(node.this, params) + _equalities(node.expression, params)
    if isinstance(node, exp.EQ):
        left, right = node.this, node.expression
        if isinstance(right, exp.Column):
            left, right = right, left
        if isinstance(left, exp.Column) and not isinstance(right, exp.Column):
            return [(left.name.upper(), _value(right, {}, params))]
    return []


def answer(query: DmvQuery, params: dict[str, str], discover_body: bytes) -> str | None:
    """The statement's rowset XML from the uncompressed Discover response, or None for a fault."""
    root = ET.fromstring(discover_body)
    if any(_local(el.tag) == "Fault" for el in root.iter()):
        return None
    rows = [_row(el) for el in root.iter() if _local(el.tag) == "row"]
    if query.where is not None:
        rows = [row for row in rows if _truth(query.where, row, params)]
    col_defs = _ROWSETS[query.rowset]["columns"]
    if query.columns is not None:
        by_name = {column["name"]: column for column in col_defs}
        col_defs = [by_name[name] for name in query.columns]
    return _build_rowset_xml(col_defs, rows)


def _row(element: ET.Element) -> dict[str, Any]:
    row: dict[str, Any] = {}
    for cell in element:
        name, text = _local(cell.tag), cell.text or ""
        if name in row:
            previous = row[name]
            row[name] = [*previous, text] if isinstance(previous, list) else [previous, text]
        else:
            row[name] = text
    return row


def _truth(node: exp.Expression, row: dict[str, Any], params: dict[str, str]) -> bool:
    if isinstance(node, exp.Paren):
        return _truth(node.this, row, params)
    if isinstance(node, exp.And):
        return _truth(node.this, row, params) and _truth(node.expression, row, params)
    if isinstance(node, exp.Or):
        return _truth(node.this, row, params) or _truth(node.expression, row, params)
    if isinstance(node, exp.Not):
        return not _truth(node.this, row, params)
    if isinstance(node, (exp.EQ, exp.NEQ)):
        # Exact, as a Discover restriction compares (``mdschema._apply_restrictions``).
        same = _value(node.this, row, params) == _value(node.expression, row, params)
        return same if isinstance(node, exp.EQ) else not same
    if isinstance(node, (exp.Column, exp.Boolean)):
        # A bare boolean column, such as [MEASURE_IS_VISIBLE].
        return _value(node, row, params).casefold() == "true"
    raise ValueError(f"Tessallite does not answer the condition {node.sql('tsql')} on a schema rowset.")


def _value(node: exp.Expression, row: dict[str, Any], params: dict[str, str]) -> str:
    if isinstance(node, exp.Column):
        value = row.get(node.name.upper(), "")
        return value[0] if isinstance(value, list) and value else str(value or "")
    if isinstance(node, exp.Literal):
        return str(node.this)
    if isinstance(node, exp.Boolean):
        return "true" if node.this else "false"
    if isinstance(node, (exp.Parameter, exp.Placeholder)):
        name = node.name.lstrip("@").lower()
        if name not in params:
            raise ValueError(f"The statement uses parameter @{node.name}, which the request does not supply.")
        return params[name]
    raise ValueError(f"Tessallite does not answer the value {node.sql('tsql')} on a schema rowset.")


def _local(tag: str) -> str:
    return tag.split("}", 1)[1] if tag.startswith("{") else tag
