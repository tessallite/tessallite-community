"""DAX query syntax tree (Bug-10554).

Reads a DAX query with the gateway's Tree-sitter grammar
(``grammars/tree-sitter-dax``) into plain nodes the planner
(``dax_plan``) works on. A statement with a syntax error is refused here with
the position of the error; nothing is guessed.
Specification: ``docs/architecture/architecture_dax-translation.md``.
"""
from __future__ import annotations

import os
import warnings
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .tree_sitter_artifacts import resolve_grammar_artifact

_ARTIFACT = resolve_grammar_artifact(
    grammar_name="dax", base_dir=Path(__file__).resolve().parent / "grammars",
)
_parser = None


def _get_parser():
    global _parser
    if _parser is None:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=FutureWarning)
            from tree_sitter import Language, Parser

            library = str(_ARTIFACT.library_path)
            if not os.path.exists(library):
                os.makedirs(os.path.dirname(library), exist_ok=True)
                Language.build_library(library, [str(_ARTIFACT.grammar_dir)])
            parser = Parser()
            parser.set_language(Language(library, "dax"))
        _parser = parser
    return _parser


@dataclass(frozen=True)
class Node:
    """One expression.

    ``kind`` is ``call`` (``name`` upper-cased function), ``column``
    (``table`` may be ``None``, ``name`` the bracketed name), ``table``
    (a quoted table name), ``ident`` (a variable or bare table name),
    ``number`` (``value`` int or float), ``string``, ``binary`` / ``unary``
    (``name`` the operator, ``IN`` and ``NOT`` upper-cased), ``tuple``
    (a table constructor's row), ``table_ctor``, ``direction`` (``ASC`` or
    ``DESC``), ``empty`` (an argument left out between commas) or
    ``var_block`` (``vars`` then ``items[0]`` the result).
    """

    kind: str
    name: str = ""
    items: tuple["Node", ...] = ()
    table: str | None = None
    value: int | float | str | None = None
    vars: tuple[tuple[str, "Node"], ...] = ()
    text: str = ""


@dataclass
class Query:
    vars: dict[str, Node] = field(default_factory=dict)
    measures: dict[str, Node] = field(default_factory=dict)
    measure_tables: dict[str, str | None] = field(default_factory=dict)
    table: Node | None = None
    order_by: list[tuple[Node, bool]] = field(default_factory=list)  # (key, descending)
    start_at: list[Node] = field(default_factory=list)


def decimal_literal(node: Node) -> Decimal:
    """Read a floating-point literal's spelling for an exact comparison."""
    try:
        return Decimal(node.text)
    except InvalidOperation:
        raise ValueError("DAX numeric literal is outside the decimal range.") from None


def classify(statement: str | None) -> str | None:
    """``"evaluate"`` or ``"define"`` when the statement is a DAX query, else
    ``None``. A DAX query starts with one of those keywords, as Analysis
    Services reads it; one with a syntax error is still DAX (and refused by
    ``parse_queries``), never read as MDX."""
    word = ""
    for ch in (statement or "").lstrip():
        if not ch.isalpha():
            break
        word += ch
    word = word.upper()
    return word.lower() if word in ("EVALUATE", "DEFINE") else None


def parse_queries(statement: str, *, reject_duplicate_definitions: bool = False) -> list[Query]:
    """One syntax tree per ``EVALUATE`` of a DAX request, all sharing its
    ``DEFINE`` (query batching, as Power BI sends it), or ``ValueError``
    naming the error."""
    source = statement.encode("utf-8")
    root = _get_parser().parse(source).root_node
    if root.has_error:
        bad = _first_error(root)
        row, col = bad.start_point if bad is not None else (0, 0)
        near = source[bad.start_byte:bad.start_byte + 40].decode("utf-8", "replace") if bad else ""
        raise ValueError(
            f"This DAX statement could not be read: syntax error at line {row + 1}, "
            f"column {col + 1} near '{near.strip()}'."
        )
    shared = Query()
    for child in root.named_children:
        if child.type == "define":
            for item in child.named_children:
                if item.type == "var_def":
                    name = _text(item.child_by_field_name("name"), source).upper()
                    if reject_duplicate_definitions and name in shared.vars:
                        raise ValueError("Repeated DAX variable definition")
                    shared.vars[name] = _expr(item.child_by_field_name("value"), source)
                elif item.type == "measure_def":
                    ref = _expr_node(item.child_by_field_name("name"), source)
                    if reject_duplicate_definitions and ref.name.upper() in shared.measures:
                        raise ValueError("Repeated DAX measure definition")
                    shared.measures[ref.name.upper()] = _expr(item.child_by_field_name("value"), source)
                    shared.measure_tables[ref.name.upper()] = ref.table
    queries = []
    for evaluate in (c for c in root.named_children if c.type == "evaluate"):
        query = Query(vars=shared.vars, measures=shared.measures, measure_tables=shared.measure_tables)
        query.table = _expr(evaluate.child_by_field_name("table"), source)
        for child in evaluate.named_children:
            if child.type == "order_by":
                for item in child.named_children:
                    direction = item.child_by_field_name("direction")
                    descending = direction is not None and _text(direction, source).upper() == "DESC"
                    query.order_by.append((_expr(item.child_by_field_name("key"), source), descending))
            elif child.type == "start_at":
                query.start_at = [_expr(c, source) for c in child.named_children]
        queries.append(query)
    return queries


def field_reference_names(statement: str) -> set[str]:
    """Names explicitly referenced by the parsed query, including DEFINE bodies."""
    queries = parse_queries(statement)
    if not queries:
        return set()
    pending = [*queries[0].vars.values(), *queries[0].measures.values()]
    for query in queries:
        if query.table is not None:
            pending.append(query.table)
        pending.extend(key for key, _ in query.order_by)
    names: set[str] = set()
    while pending:
        node = pending.pop()
        if node.kind == "column":
            names.add(node.name.casefold())
        pending.extend(node.items)
        pending.extend(value for _, value in node.vars)
    return names


def comment_free_dax(statement: str) -> str:
    """Remove only comments recognized by the DAX grammar."""
    source = bytearray(statement, "utf-8")
    stack = [_get_parser().parse(bytes(source)).root_node]
    while stack:
        node = stack.pop()
        if node.type == "comment":
            source[node.start_byte:node.end_byte] = b" " * (node.end_byte - node.start_byte)
        else:
            stack.extend(node.named_children)
    return source.decode("utf-8")


def _first_error(node):
    if node.type == "ERROR" or node.is_missing:
        return node
    for child in node.children:
        found = _first_error(child)
        if found is not None:
            return found
    return None


def _text(node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8")


def _expr(node, source: bytes) -> Node:
    """Convert an ``expression`` (or a node inside one)."""
    if node.type == "expression":
        node = node.named_children[0]
    return _expr_node(node, source)


def _quoted_end(text: str) -> int:
    """Index just past a leading ``'...'`` name (``''`` is an escaped quote)."""
    i = 1
    while i < len(text):
        if text[i] == "'":
            if text[i + 1:i + 2] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    return len(text)


def _unquote(text: str, quote: str) -> str:
    return text[1:-1].replace(quote * 2, quote)


def _expr_node(node, source: bytes) -> Node:
    kind = node.type
    text = _text(node, source)
    if kind == "expression":
        return _expr(node, source)
    if kind == "column_ref":
        table_end = _quoted_end(text) if text.startswith("'") else 0
        bracket = text.index("[", table_end)
        table = text[:bracket].strip()
        name = text[bracket + 1:-1].replace("]]", "]")
        if table.startswith("'"):
            table = _unquote(table, "'")
        return Node("column", name=name, table=table or None, text=text)
    if kind in ("table_name", "identifier") and text.upper() in ("TRUE", "FALSE"):
        # DAX boolean literals; the same value as TRUE() and FALSE().
        return Node("call", name=text.upper(), text=text)
    if kind == "table_name":
        return Node("table", name=_unquote(text, "'"), text=text)
    if kind == "identifier":
        return Node("ident", name=text, text=text)
    if kind == "number":
        return Node("number", value=int(text) if text.isdigit() else float(text), text=text)
    if kind == "string":
        return Node("string", value=_unquote(text, '"'), text=text)
    if kind == "direction":
        return Node("direction", name=text.upper(), text=text)
    if kind == "paren":
        return _expr(node.named_children[0], source)
    if kind == "call":
        name = _text(node.child_by_field_name("function"), source).upper()
        # Arguments by position: a comma with nothing before it is a left-out
        # argument (``empty``), as in RANKX(t, e, , ASC).
        args: list[Node] = []
        slot: Node | None = None
        for child in node.children[2:]:
            if child.type in (",", ")"):
                if child.type == "," or slot is not None or args:
                    args.append(slot or Node("empty", text=""))
                slot = None
            elif child.is_named:
                slot = _expr_node(child, source)
        left_out = [i for i, a in enumerate(args) if a.kind == "empty"]
        if left_out and not (name == "RANKX" and left_out == [2]):
            raise ValueError(f"DAX {name}() with an argument left out is not answered by this server.")
        return Node("call", name=name, items=tuple(args), text=text)
    if kind == "binary":
        left, right = node.named_children[0], node.named_children[-1]
        operator = node.child_by_field_name("operator")
        return Node("binary", name=_text(operator, source).upper(),
                    items=(_expr(left, source), _expr(right, source)), text=text)
    if kind == "unary":
        operator = node.child_by_field_name("operator")
        return Node("unary", name=_text(operator, source).upper(),
                    items=(_expr(node.named_children[-1], source),), text=text)
    if kind == "table_constructor":
        return Node("table_ctor", items=tuple(_expr(c, source) for c in node.named_children), text=text)
    if kind == "row_constructor":
        return Node("tuple", items=tuple(_expr(c, source) for c in node.named_children), text=text)
    if kind == "var_block":
        names = [c for c in node.children if c.type == "identifier"]
        values = [c for c in node.children if c.type == "expression"]
        pairs = tuple((_text(n, source).upper(), _expr(v, source)) for n, v in zip(names, values))
        return Node("var_block", items=(_expr(values[-1], source),), vars=pairs, text=text)
    raise ValueError(f"This DAX statement could not be read near '{text[:40]}'.")
