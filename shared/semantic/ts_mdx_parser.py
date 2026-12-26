"""
Tree-sitter MDX walker — produces a ParsedMDX IR from MDX statements.

Walks the CST produced by the Tree-sitter MDX grammar and extracts
axis expressions, WITH MEMBER definitions, WHERE clause members,
DIMENSION PROPERTIES, and subselect filters.

The IR replaces the collection of regex helpers in mdx_execute.py and
xmla_server.py with a single structured parse result.
"""
from __future__ import annotations

import logging
import os
import re
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache, wraps
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock, local
from typing import Any

from .tree_sitter_artifacts import resolve_grammar_artifact

logger = logging.getLogger(__name__)

# What one statement's readers have already parsed, while that statement runs.
# Dozens of readers each ask for the same axis text; one that names a thousand
# members takes a large part of a second to read each time. The entries live
# only as long as the scope, so a large statement is never kept between
# requests, and the text they may hold is bounded.
_MAX_STATEMENT_SCOPE_CHARS = 4_000_000


class _StatementScope:
    def __init__(self) -> None:
        self.results: dict[tuple, Any] = {}
        self.chars = 0


_statement_scope: ContextVar[_StatementScope | None] = ContextVar(
    "mdx_statement_scope", default=None,
)


@contextmanager
def statement_parse_scope():
    """Parse each text once while a statement runs; nested use shares the scope."""
    if _statement_scope.get() is not None:
        yield
        return
    token = _statement_scope.set(_StatementScope())
    try:
        yield
    finally:
        _statement_scope.reset(token)


def _once_per_statement(read):
    """Reuse a reader's result for the same text within ``statement_parse_scope``.

    Only for readers whose result is immutable, or a list of immutable items:
    the caller of a list reader gets its own list.
    """
    @wraps(read)
    def reader(text, **options):
        scope = _statement_scope.get()
        if scope is None or not text:
            return read(text, **options)
        key = (read, text, *sorted(options.items()))
        if key in scope.results:
            result = scope.results[key]
        else:
            result = read(text, **options)
            if scope.chars + len(text) <= _MAX_STATEMENT_SCOPE_CHARS:
                scope.chars += len(text)
                scope.results[key] = result
        return list(result) if isinstance(result, list) else result
    return reader

_PRODUCT_ROOT = Path(__file__).resolve().parents[2]
_GRAMMARS_ROOT = _PRODUCT_ROOT / "services/gateway/src/dax/grammars"
if not _GRAMMARS_ROOT.is_dir():
    _GRAMMARS_ROOT = _PRODUCT_ROOT / "src/dax/grammars"
_ARTIFACT = resolve_grammar_artifact(grammar_name="mdx", base_dir=_GRAMMARS_ROOT)
_GRAMMAR_DIR = str(_ARTIFACT.grammar_dir)
_LIBRARY_PATH = str(_ARTIFACT.library_path)
_SO_PATH = _LIBRARY_PATH

# Each replica loads one native parser per calling thread from the grammar.
# No tenant state. Thread exit or restart discards it for lazy reconstruction.
_parsers = local()
_language = None
_language_lock = Lock()


class MDXParserUnavailableError(RuntimeError):
    """Raised when the Tree-sitter MDX parser cannot be loaded."""


def _load_parser():
    """Share the grammar, with a separate mutable parser for each thread."""
    global _language
    if hasattr(_parsers, "parser"):
        return _parsers.parser
    try:
        from tree_sitter import Language, Parser

        with _language_lock:
            if _language is None:
                with warnings.catch_warnings():
                    warnings.filterwarnings("ignore", category=FutureWarning)
                    if not os.path.exists(_LIBRARY_PATH):
                        os.makedirs(os.path.dirname(_LIBRARY_PATH), exist_ok=True)
                        Language.build_library(_LIBRARY_PATH, [_GRAMMAR_DIR])
                    _language = Language(_LIBRARY_PATH, "mdx")
        parser = Parser()
        parser.set_language(_language)
        _parsers.parser = parser
        return parser
    except (ImportError, OSError, AttributeError) as exc:
        raise MDXParserUnavailableError(
            "Tree-sitter MDX parser is unavailable; install tree_sitter and "
            "ensure the MDX grammar can be built."
        ) from exc


@dataclass
class WithMemberDef:
    """A WITH MEMBER definition extracted from MDX."""
    name: str
    expression: str
    properties: dict[str, str] = field(default_factory=dict)
    span: tuple[int, int] = (-1, -1)
    name_span: tuple[int, int] = (-1, -1)
    expression_span: tuple[int, int] = (-1, -1)


@dataclass
class WithSetDef:
    """A WITH SET definition extracted from MDX."""
    name: str
    expression: str
    span: tuple[int, int] = (-1, -1)


@dataclass
class AxisDef:
    """A single axis definition (COLUMNS or ROWS)."""
    axis_name: str
    non_empty: bool
    raw_expr: str
    dim_properties: list[str] = field(default_factory=list)


@dataclass
class WhereMember:
    """A member reference from the WHERE clause.

    ``segments`` keep each part's kind, so a ``&[key]`` and a ``[name]`` that
    begins with ``&`` stay different members.
    """
    segments: tuple[MdxSegment, ...]

    @property
    def parts(self) -> list[str]:
        """The segment texts, without their kind."""
        return [segment.text for segment in self.segments]


@dataclass
class ParsedMDX:
    """Structured representation of a parsed MDX statement."""
    with_members: list[WithMemberDef] = field(default_factory=list)
    # Declarations with parser-owned names/spans but no executable expression.
    # These preserve source boundaries for extraction while remaining out of
    # the calculated-member execution list.
    incomplete_with_members: list[WithMemberDef] = field(default_factory=list)
    declared_member_count: int = 0
    with_sets: list[WithSetDef] = field(default_factory=list)
    axes: list[AxisDef] = field(default_factory=list)
    cube_name: str = ""
    where_members: list[WhereMember] = field(default_factory=list)
    # None means the statement did not request CELL PROPERTIES; an empty list
    # is reserved for a present clause whose values could not be read.
    cell_properties: list[str] | None = None
    # The slicer as written, between the WHERE tuple's outer parentheses.
    where_text: str = ""
    where_span: tuple[int, int] = (-1, -1)
    with_clause_span: tuple[int, int] = (-1, -1)
    with_clause_has_error: bool = False
    select_statement_span: tuple[int, int] = (-1, -1)
    from_clause_span: tuple[int, int] = (-1, -1)
    from_where_span: tuple[int, int] = (-1, -1)
    subselect: ParsedMDX | None = None
    # True when the concrete syntax tree contains a subselect node, including
    # when an unrelated syntax error prevents the full ParsedMDX from forming.
    contains_subselect: bool = False
    raw_mdx: str = ""
    warnings: list[str] = field(default_factory=list)
    is_drillthrough: bool = False
    maxrows: int | None = None
    return_columns: list[list[str]] = field(default_factory=list)
    # Wave C #3: True when the Tree-sitter CST carries a syntax/ERROR/MISSING node
    # anywhere under the root. The XMLA Execute admission gate
    # (xmla_server._parse_mdx_for_execute) FAILS CLOSED on this — a statement the
    # structured parser could not cleanly parse must never reach the regex/SQL
    # translator (a fallback interpretation is not an admissible answer).
    has_error: bool = False

    def axis_expr(self, axis_name: str) -> str:
        """Get the raw expression for a named axis (COLUMNS/ROWS or 0/1)."""
        normalized = axis_name.upper()
        alias = {"COLUMNS": "0", "0": "0", "ROWS": "1", "1": "1"}
        target = alias.get(normalized, normalized)
        for ax in self.axes:
            ax_norm = alias.get(ax.axis_name.upper(), ax.axis_name)
            if ax_norm == target:
                return ax.raw_expr
        return ""


def parse_mdx(mdx: str) -> ParsedMDX:
    """Parse an MDX statement into a ParsedMDX IR using Tree-sitter."""
    parser = _load_parser()
    source = mdx.encode("utf-8")
    tree = _parse_source(parser, source)
    root = tree.root_node
    result = ParsedMDX(raw_mdx=mdx)

    if root.has_error:
        # Wave C #3: record the structured-parse failure as an authoritative flag,
        # not merely an advisory warning. The Execute admission gate reads this to
        # fail closed; the warning string is retained for diagnostics/logging.
        result.has_error = True
        result.warnings.append("Tree-sitter parse error in MDX")

    # One byte-to-character map serves every declaration, axis, slicer and
    # nested subselect span from this parse. Rebuilding it in each WITH walker
    # makes localized statements quadratic in source length.
    offsets = _CharOffsets(mdx, 0)
    _walk_source_file(root, result, source, offsets)
    result.contains_subselect = (
        _contains_cst_node(root, "subselect")
        if result.has_error else result.subselect is not None
    )
    return result


def is_refresh_cube_statement(statement: str | None) -> bool:
    """Whether the MDX grammar parsed an XMLA REFRESH CUBE command."""
    if not statement:
        return False
    tree = _parse_source(_load_parser(), statement.encode("utf-8"))
    root = tree.root_node
    return not root.has_error and any(
        child.type == "refresh_cube_statement" for child in root.children
    )


@dataclass
class SessionMemberStatement:
    """A parsed ``CREATE [SESSION] MEMBER`` or ``DROP MEMBER`` statement.

    ``created`` holds the one definition of a CREATE, read by the WITH MEMBER
    walker (name, expression, properties, spans into the statement).
    ``dropped`` holds the member names of a DROP, as written.
    """

    created: WithMemberDef | None = None
    dropped: tuple[str, ...] = ()


def parse_session_member_statement(
    statement: str | None,
) -> SessionMemberStatement | None:
    """Read a session calculated-member statement, or None for anything else.

    None is also returned when the statement does not parse cleanly; the
    Execute admission gate then refuses it like any other malformed statement.
    """
    if not statement:
        return None
    source = statement.encode("utf-8")
    root = _parse_source(_load_parser(), source).root_node
    if root.has_error:
        return None
    for child in root.children:
        if child.type == "create_member_statement":
            definition = next(
                (c for c in child.children if c.type == "with_member_def"), None,
            )
            if definition is None:
                return None
            holder = ParsedMDX(raw_mdx=statement)
            _walk_with_member_def(
                definition, holder, source, _CharOffsets(statement, 0),
            )
            if holder.has_error or len(holder.with_members) != 1:
                return None
            return SessionMemberStatement(created=holder.with_members[0])
        if child.type == "drop_member_statement":
            return SessionMemberStatement(dropped=tuple(
                _node_text(c, source) for c in child.children
                if c.type == "dotted_ref"
            ))
    return None


@dataclass
class SessionCubeStatement:
    """Parser-owned CREATE SESSION CUBE definitions in their written order.

    Parameters are JSON-shaped so the existing session store can retain the
    exact source, alias and grouping associations without another lexer.
    References remain MDX references, including escaped/chained member keys;
    the cube adapter resolves them against the caller's governed base model.
    """

    name: str
    sources: tuple[str, ...]
    parameters: tuple[dict[str, Any], ...]


def parse_session_cube_statement(
    statement: str | None,
) -> SessionCubeStatement | None:
    """Read a complete session-cube definition; never recover malformed DDL."""
    if not statement:
        return None
    source = statement.encode("utf-8")
    root = _parse_source(_load_parser(), source).root_node
    if root.has_error:
        return None
    definition = next(
        (node for node in root.named_children
         if node.type == "create_session_cube_statement"), None,
    )
    if definition is None:
        return None

    def text_field(node, name: str) -> str:
        child = node.child_by_field_name(name)
        return _node_text(child, source) if child is not None else ""

    def element(node) -> dict[str, Any]:
        kind = node.type.removeprefix("session_cube_")
        if kind in {"measure", "dimension"}:
            value = {
                "kind": kind, "source": text_field(node, "source"),
                "alias": text_field(node, "alias"),
                "hidden": node.child_by_field_name("hidden") is not None,
            }
            if kind == "dimension":
                value.update({
                    "from": text_field(node, "from"),
                    "not_related": node.child_by_field_name("not_related") is not None,
                    "content": [element(item) for holder in node.named_children
                                if holder.type == "session_cube_dimension_content"
                                for item in holder.named_children],
                })
            return value
        if kind == "level":
            return {
                "kind": kind, "name": text_field(node, "name"),
                "alias": text_field(node, "alias"),
                "grouping": node.child_by_field_name("grouping") is not None,
                "no_properties": node.child_by_field_name("no_properties") is not None,
                "properties": [text_field(item, "name") for item in node.named_children
                               if item.type == "session_cube_property"],
            }
        if kind == "group":
            return {
                "kind": kind, "name": text_field(node, "name"),
                "content": [element(item) for item in node.named_children
                            if item.type in {"session_cube_group", "session_cube_member"}],
            }
        if kind == "member":
            return {"kind": kind, "name": text_field(node, "name")}
        if kind == "default_member":
            return {"kind": kind, "expression": text_field(node, "expression")}
        raise ValueError(f"Unrecognized session cube clause: {node.type}")

    return SessionCubeStatement(
        name=text_field(definition, "name"),
        sources=tuple(_node_text(node, source) for node in definition.children_by_field_name("source")),
        parameters=tuple(element(node) for node in definition.named_children
                         if node.type in {"session_cube_measure", "session_cube_dimension"}),
    )


def parse_session_cube_drop(statement: str | None) -> str | None:
    """The written cube name of a ``DROP SESSION CUBE`` statement, else None."""
    if not statement:
        return None
    source = statement.encode("utf-8")
    root = _parse_source(_load_parser(), source).root_node
    if root.has_error:
        return None
    for node in root.named_children:
        if node.type == "drop_session_cube_statement":
            return _node_text(node.child_by_field_name("name"), source)
    return None


def _contains_cst_node(node, node_type: str) -> bool:
    """Whether a concrete syntax subtree contains a node of *node_type*."""
    if node.type == node_type:
        return True
    return any(_contains_cst_node(child, node_type) for child in node.children)


def _contains_missing_node(node) -> bool:
    """Whether tree-sitter inserted a missing token in this syntax subtree."""
    if getattr(node, "is_missing", False):
        return True
    return any(_contains_missing_node(child) for child in node.children)


@_once_per_statement
def strip_mdx_literals_and_comments(
    mdx: str, *, comments_only: bool = False, preserve_bytes: bool = False,
) -> str:
    """Mask MDX literals/comments while preserving source character positions.

    The MDX parser facade owns this normalization because its consumers use it
    only to prepare MDX for syntax classification or legacy diagnostics.
    ``comments_only`` keeps bracketed names and quoted data intact while hiding
    comments. It retains unterminated block comments so parsing can refuse
    them. Normal mode hides names and literals too. For tree-sitter,
    ``preserve_bytes`` keeps the original UTF-8 offsets of unmasked text.
    """
    out: list[str] = []
    i = 0
    n = len(mdx)
    while i < n:
        ch = mdx[i]
        if ch == "[":
            start = i
            i += 1
            while i < n:
                if mdx[i] == "]":
                    if i + 1 < n and mdx[i + 1] == "]":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(mdx[start:i] if comments_only else " " * (i - start))
            continue
        if ch in ('"', "'"):
            quote = ch
            start = i
            i += 1
            while i < n:
                if mdx[i] == quote:
                    if i + 1 < n and mdx[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(mdx[start:i] if comments_only else " " * (i - start))
            continue
        if (ch == "/" and i + 1 < n and mdx[i + 1] == "/") or (
            ch == "-" and i + 1 < n and mdx[i + 1] == "-"
        ):
            while i < n and mdx[i] != "\n":
                out.append(" " * (len(mdx[i].encode("utf-8")) if preserve_bytes else 1))
                i += 1
            continue
        if ch == "/" and i + 1 < n and mdx[i + 1] == "*":
            output_start = len(out)
            depth = 1
            out.append("  ")
            i += 2
            while i < n and depth > 0:
                if mdx[i] == "/" and i + 1 < n and mdx[i + 1] == "*":
                    depth += 1
                    out.append("  ")
                    i += 2
                elif mdx[i] == "*" and i + 1 < n and mdx[i + 1] == "/":
                    depth -= 1
                    out.append("  ")
                    i += 2
                else:
                    out.append(" " * (len(mdx[i].encode("utf-8")) if preserve_bytes else 1))
                    i += 1
            if depth and comments_only:
                # Preserve an invalid opener without a nested closer that the
                # grammar's non-nesting comment token could mistake for its end.
                out[output_start] = "/*"
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _parse_source(parser, source: bytes):
    # Analysis Services permits nested block comments. Mask them with the
    # diagnostic lexer before tree-sitter so both readers agree, retaining
    # byte offsets into the original source for every parsed reference.
    if any(marker in source for marker in (b"/*", b"//", b"--")):
        source = strip_mdx_literals_and_comments(
            source.decode("utf-8"), comments_only=True, preserve_bytes=True,
        ).encode("utf-8")
    return parser.parse(source)


def with_member_diagnostic_hints(mdx: str) -> tuple[int, bool]:
    """Best-effort WITH hints for direct diagnostics when parsing is unavailable.

    This lexical view may only decide whether a response-builder helper must
    surface a parse failure. It never admits or interprets a query; XMLA Execute
    faults at its structured-parser admission gate.
    """
    visible = strip_mdx_literals_and_comments(mdx or "")
    member_count = len(re.findall(r"\bMEMBER\b", visible, re.IGNORECASE))
    begins_with_with = bool(re.match(r"^\s*WITH\b", visible, re.IGNORECASE))
    return member_count, begins_with_with


def _node_text(node, source: bytes) -> str:
    """Extract the text content of a node."""
    return source[node.start_byte:node.end_byte].decode("utf-8")


def _bracket_body(text: str) -> str:
    """The name inside ``[...]``, with MDX's ``]]`` escape read as ``]``."""
    if text.startswith("[") and text.endswith("]"):
        return text[1:-1].replace("]]", "]")
    return text


def _walk_source_file(node, result: ParsedMDX, source: bytes, offsets) -> None:
    """Walk the root source_file → mdx_statement | drillthrough_statement."""
    for child in node.children:
        if child.type == "drillthrough_statement":
            _walk_drillthrough_statement(child, result, source, offsets)
        elif child.type == "mdx_statement":
            _walk_mdx_statement(child, result, source, offsets)
        elif child.type == "with_clause":
            _walk_with_clause(child, result, source, offsets)
        elif child.type == "select_statement":
            _walk_select_statement(child, result, source, offsets)
    if (
        result.select_statement_span == (-1, -1)
        and result.with_clause_span != (-1, -1)
    ):
        keyword = _first_node_after(
            node, "select_keyword", result.with_clause_span[1], offsets,
        )
        if keyword is not None:
            result.select_statement_span = (
                offsets(keyword.start_byte), offsets(node.end_byte),
            )


def _first_node_after(node, node_type: str, char_offset: int, offsets):
    """Find the first syntax node of a type after a character offset."""
    if node.type == node_type and offsets(node.start_byte) >= char_offset:
        return node
    for child in node.children:
        found = _first_node_after(child, node_type, char_offset, offsets)
        if found is not None:
            return found
    return None


def _walk_drillthrough_statement(node, result: ParsedMDX, source: bytes, offsets) -> None:
    """Walk drillthrough_statement → DRILLTHROUGH [maxrows] [with] select [return]."""
    result.is_drillthrough = True
    for child in node.children:
        if child.type == "maxrows_clause":
            count_field = child.child_by_field_name("count")
            if count_field:
                try:
                    result.maxrows = int(_node_text(count_field, source))
                except ValueError:
                    result.warnings.append("Invalid MAXROWS value")
        elif child.type == "with_clause":
            _walk_with_clause(child, result, source, offsets)
        elif child.type == "select_statement":
            _walk_select_statement(child, result, source, offsets)
        elif child.type == "return_clause":
            _walk_return_clause(child, result, source)


def _walk_return_clause(node, result: ParsedMDX, source: bytes) -> None:
    """Walk return_clause → RETURN return_column, ..."""
    for child in node.children:
        if child.type == "return_column":
            for gc in child.children:
                if gc.type == "dotted_ref":
                    parts = _dotted_ref_parts(gc, source)
                    if parts:
                        result.return_columns.append(parts)


def _walk_mdx_statement(node, result: ParsedMDX, source: bytes, offsets) -> None:
    """Walk mdx_statement → with_clause? select_statement."""
    for child in node.children:
        if child.type == "with_clause":
            _walk_with_clause(child, result, source, offsets)
        elif child.type == "ERROR" and result.with_clause_span != (-1, -1):
            # Tree-sitter may recover a malformed trailing MEMBER as a sibling
            # ERROR after the valid WITH clause. Count it from this syntax-owned
            # error span so response construction refuses partial declarations.
            error_text = _node_text(child, source).lstrip()
            if error_text[:6].casefold() == "member" and (
                len(error_text) == 6 or error_text[6].isspace()
            ):
                result.declared_member_count += 1
        elif child.type == "select_statement":
            _walk_select_statement(child, result, source, offsets)


def _walk_with_clause(node, result: ParsedMDX, source: bytes, offsets) -> None:
    """Walk with_clause → WITH (with_member_def | with_set_def)+."""
    result.with_clause_span = (
        offsets(node.start_byte), offsets(node.end_byte),
    )
    for child in node.children:
        if child.type == "with_member_def":
            result.declared_member_count += 1
            _walk_with_member_def(child, result, source, offsets)
        elif child.type == "with_set_def":
            _walk_with_set_def(child, result, source, offsets)
        elif child.type == "ERROR":
            error_text = _node_text(child, source).lstrip()
            if error_text.startswith(("/*", "//", "--")):
                result.with_clause_has_error = True


def _named_children(node) -> list:
    """Named children of a CST node (tolerant of tree_sitter API differences)."""
    nc = getattr(node, "named_children", None)
    if nc is not None:
        return list(nc)
    return [c for c in node.children if getattr(c, "is_named", False)]


def decode_mdx_string(literal: str) -> str:
    """Decode one grammar-owned MDX string literal."""
    quote = literal[0]
    return literal[1:-1].replace(quote * 2, quote)


def encode_mdx_string_body(text: str, quote: str = '"') -> str:
    """Escape text written into the body of an MDX string literal."""
    return text.replace(quote, quote * 2)


def _calc_expression_text(node, source: bytes) -> str:
    """Text of a WITH MEMBER/SET body, stripping the SSAS single-quote delimiters.

    SSAS writes ``... AS '<expression>'``; the single quotes delimit the body and
    are NOT part of the expression. The quotes are stripped ONLY when the ENTIRE
    body is a SINGLE single-quoted string literal. A multi-atom expression that
    merely begins and ends with a quote — ``'pre' + [M].[X] + 'post'`` — is
    returned verbatim, NOT mangled (WC3-U1). A bare, unquoted body is unchanged.
    """
    raw = _node_text(node, source).strip()
    current = node
    while current.type in {
        "calc_expression", "calc_comparison_expression",
        "calc_additive_expression", "calc_multiplicative_expression",
        "calc_unary_expression", "calc_power_expression", "calc_power_operand", "calc_primary",
    }:
        named = _named_children(current)
        if len(named) != 1:
            break
        current = named[0]
    if current.type == "string_literal":
        tok = _node_text(current, source).strip()
        if (
            tok == raw and len(tok) >= 2
            and tok[0] == "'" and tok[-1] == "'"
        ):
            return decode_mdx_string(tok).strip()
    return raw


def _walk_with_member_def(node, result: ParsedMDX, source: bytes, offsets) -> None:
    """Walk with_member_def → MEMBER name AS expression [, property]*."""
    name = ""
    expression = ""
    properties: dict[str, str] = {}

    for child in node.children:
        if child.type == "dotted_ref" and hasattr(child, "is_named") and child.is_named:
            if not name:
                name = _node_text(child, source)
        elif child.type == "calc_expression":
            expression = _calc_expression_text(child, source)
        elif child.type == "member_property":
            _walk_member_property(child, properties, source)

    name_field = node.child_by_field_name("name")
    expr_field = node.child_by_field_name("expression")
    name_span = (-1, -1)
    expression_span = (-1, -1)
    if name_field:
        name = _node_text(name_field, source)
        name_span = (offsets(name_field.start_byte), offsets(name_field.end_byte))
    if expr_field:
        expression = _calc_expression_text(expr_field, source)
        expression_span = (offsets(expr_field.start_byte), offsets(expr_field.end_byte))
    incomplete = expr_field is None or _contains_missing_node(node)
    if incomplete:
        result.has_error = True
        if not any("parse error" in warning.casefold() for warning in result.warnings):
            result.warnings.append("Tree-sitter parse error in MDX")
        result.warnings.append("Incomplete WITH MEMBER definition")
    member = WithMemberDef(
        name=name,
        expression=expression,
        properties=properties,
        span=(offsets(node.start_byte), offsets(node.end_byte)),
        name_span=name_span,
        expression_span=expression_span,
    )
    if incomplete:
        # Keep the declaration boundary for extraction, but expose only
        # complete definitions as executable calculated members.
        result.incomplete_with_members.append(member)
    else:
        result.with_members.append(member)


def _walk_member_property(node, properties: dict[str, str], source: bytes) -> None:
    """Walk member_property → identifier = value.

    Property names are case-insensitive in MDX, so they are keyed in upper case.
    A string value is read without its delimiters, either quote kind.
    """
    key = ""
    value = ""
    for child in node.children:
        if child.type == "identifier":
            key = _node_text(child, source)
        elif child.type in ("string_literal", "number", "dotted_ref"):
            value = _node_text(child, source)
            if child.type == "string_literal":
                value = decode_mdx_string(value)
    if key:
        properties[key.upper()] = value


def _walk_with_set_def(node, result: ParsedMDX, source: bytes, offsets) -> None:
    """Walk with_set_def → SET name AS expression."""
    name = ""
    expression = ""

    name_field = node.child_by_field_name("name")
    expr_field = node.child_by_field_name("expression")
    if name_field:
        name = _node_text(name_field, source)
    if expr_field:
        expression = _calc_expression_text(expr_field, source)

    result.with_sets.append(WithSetDef(
        name=name,
        expression=expression,
        span=(offsets(node.start_byte), offsets(node.end_byte)),
    ))


def _walk_select_statement(node, result: ParsedMDX, source: bytes, offsets) -> None:
    """Walk select_statement → SELECT axis_list? FROM from_clause WHERE?."""
    result.select_statement_span = (
        offsets(node.start_byte), offsets(node.end_byte),
    )
    children = list(node.children)
    from_index = next(
        (idx for idx, child in enumerate(children) if child.type == "from_clause"),
        -1,
    )
    if from_index >= 0:
        from_child = children[from_index]
        from_keyword = node.child_by_field_name("from_keyword")
        if from_keyword is not None:
            start = offsets(from_keyword.start_byte)
            from_end = offsets(from_child.end_byte)
            where_child = next(
                (child for child in children[from_index + 1:] if child.type == "where_clause"),
                None,
            )
            where_end = offsets(where_child.end_byte) if where_child is not None else from_end
            result.from_clause_span = (start, from_end)
            result.from_where_span = (start, where_end)

    for child in node.children:
        if child.type == "axis_list":
            _walk_axis_list(child, result, source)
        elif child.type == "from_clause":
            _walk_from_clause(child, result, source, offsets)
        elif child.type == "where_clause":
            _walk_where_clause(child, result, source, offsets)
        elif child.type == "cell_properties":
            _walk_cell_properties(child, result, source)


def _walk_cell_properties(node, result: ParsedMDX, source: bytes) -> None:
    """Walk CELL PROPERTIES names from the statement grammar."""
    result.cell_properties = []
    for child in node.children:
        if child.type == "identifier":
            result.cell_properties.append(_node_text(child, source))
        elif child.type == "dotted_ref":
            parts = _dotted_ref_parts(child, source)
            if parts:
                result.cell_properties.append(".".join(parts))


def _walk_axis_list(node, result: ParsedMDX, source: bytes) -> None:
    """Walk axis_list → axis_def (, axis_def)*."""
    for child in node.children:
        if child.type == "axis_def":
            _walk_axis_def(child, result, source)


def _walk_axis_def(node, result: ParsedMDX, source: bytes) -> None:
    """Walk axis_def → [NON EMPTY] axis_body [DIMENSION PROPERTIES] ON axis_id."""
    non_empty = False
    raw_expr = ""
    axis_name = ""
    dim_props: list[str] = []

    full_text = _node_text(node, source)
    if re.match(r'\s*NON\s+EMPTY\b', full_text, re.IGNORECASE):
        non_empty = True

    for child in node.children:
        if child.type == "axis_body":
            raw_expr = _node_text(child, source).strip()
        elif child.type == "axis_id":
            axis_name = _node_text(child, source).upper()
        elif child.type == "dim_properties":
            dim_props = _walk_dim_properties(child, source)

    axis_field = node.child_by_field_name("axis_name")
    body_field = node.child_by_field_name("body")
    if axis_field:
        axis_name = _node_text(axis_field, source).upper()
    if body_field:
        raw_expr = _node_text(body_field, source).strip()

    result.axes.append(AxisDef(
        axis_name=axis_name,
        non_empty=non_empty,
        raw_expr=raw_expr,
        dim_properties=dim_props,
    ))


def _walk_dim_properties(node, source: bytes) -> list[str]:
    """Walk dim_properties → DIMENSION PROPERTIES ref, ref, ..."""
    props: list[str] = []
    for child in node.children:
        if child.type in ("dotted_ref", "identifier"):
            props.append(_node_text(child, source))
    return props


def _walk_from_clause(node, result: ParsedMDX, source: bytes, offsets) -> None:
    """Walk from_clause → bracket_name | subselect."""
    for child in node.children:
        if child.type == "bracket_name":
            result.cube_name = _bracket_body(_node_text(child, source))
        elif child.type == "subselect":
            sub = ParsedMDX(raw_mdx=_node_text(child, source))
            for sc in child.children:
                if sc.type == "select_statement":
                    _walk_select_statement(sc, sub, source, offsets)
            result.subselect = sub


def _walk_where_clause(node, result: ParsedMDX, source: bytes, offsets) -> None:
    """Walk where_clause → WHERE where_tuple."""
    for child in node.children:
        if child.type == "dotted_ref":
            # A bare single-member slicer (no tuple parentheses).
            result.where_text = _node_text(child, source)
            result.where_span = (offsets(child.start_byte), offsets(child.end_byte))
            result.where_members.append(WhereMember(_ref_segments(child, source, offsets)))
        elif child.type == "where_tuple":
            kids = [c for c in child.children if c.type not in ("comment",)]
            if len(kids) >= 2 and kids[0].type == "(" and kids[-1].type == ")":
                result.where_text = source[kids[0].end_byte:kids[-1].start_byte].decode("utf-8")
                result.where_span = (
                    offsets(kids[0].end_byte), offsets(kids[-1].start_byte),
                )
            _walk_where_tuple(child, result, source, offsets)


def _walk_where_tuple(node, result: ParsedMDX, source: bytes, offsets) -> None:
    """Walk where_tuple → ( member | set | paren_group | func_call | ... ).

    dotted_ref and set_literal are the common slicer shapes. A nested-paren tuple
    ``(([geo]...), ([time]...))`` (newly admissible after the WHERE widening) wraps
    its members in ``paren_group`` nodes — recurse into those so every slicer
    member reaches ``where_members`` and the downstream fail-loud filter audit
    (Bug-3622) can see it. Function-call slicers (KPIValue/STRTOSET/...) are opaque
    and are NOT descended into as tuple members.
    """
    # Bug-9454: the operands now sit under comma-separated ``where_item``
    # nodes; an older tree (no where_item) is walked directly.
    items = [c for c in node.children if c.type == "where_item"] or [node]
    for item in items:
        for child in item.children:
            if child.type == "dotted_ref":
                result.where_members.append(WhereMember(_ref_segments(child, source, offsets)))
            elif child.type in ("set_literal", "paren_group"):
                for sc in child.children:
                    if sc.type == "dotted_ref" or (sc.type == "axis_token" and sc.children):
                        _extract_where_set_members(sc, result, source, offsets)


def _extract_where_set_members(node, result: ParsedMDX, source: bytes, offsets) -> None:
    """Extract dotted_ref members from set literals / paren-groups in a WHERE.

    Bug-9454: each dotted_ref is recorded exactly once. The axis_token branch
    used to append its dotted_ref children AND then recurse into them, so
    ``WHERE (([geo].[geo].&[US]))`` listed the same member twice.
    """
    if node.type == "dotted_ref":
        result.where_members.append(WhereMember(_ref_segments(node, source, offsets)))
        return
    for child in node.children:
        if child.type in ("dotted_ref", "axis_token", "set_literal", "paren_group"):
            _extract_where_set_members(child, result, source, offsets)


def _dotted_ref_parts(node, source: bytes) -> list[str]:
    """The texts of a dotted_ref's segments: bracket names, keys and identifiers.

    Used for names (RETURN columns, CELL PROPERTIES); a member reference keeps
    its segment kinds instead (``WhereMember``).
    """
    return [segment.text for segment in _ref_segments(node, source, lambda _byte: -1)]


# ---------------------------------------------------------------------------
# Expression view: an axis body or slicer content as parsed nodes
# ---------------------------------------------------------------------------
#
# Bug-8721 / Bug-8941 (lane L18): the gateway's MDX extraction reads calls,
# arguments, member references and operators from these nodes, not from text
# patterns. A node's ``start``/``end`` are CHARACTER offsets into the text that
# was parsed, so a span recorded from one parse can be checked against that
# exact text.

_EXPR_PREFIX = "SELECT {"
_EXPR_SUFFIX = "\n} ON 0 FROM [x]"

_TOKEN_KIND = {
    "dotted_ref": "ref",
    "member_access": "access",
    "calc_member_access": "access",
    "set_literal": "set",
    "func_call": "call",
    "paren_group": "group",
    "number": "number",
    "string_literal": "string",
    "identifier": "name",
    "op": "op",
    "at_param": "param",
    ",": "comma",
    ":": "colon",
}


@dataclass(frozen=True)
class MdxSegment:
    """One segment of a member reference: a ``[name]``, a ``&[key]`` or a bare identifier."""

    kind: str  # "name" | "key" | "ident"
    text: str  # the name or key with ``]]`` read as ``]``; the identifier as written
    dotted: bool = True  # written after a "." (False for the first segment and for &[k]&[k])
    start: int = -1  # character offset in the expression passed to the parser
    end: int = -1


@dataclass(frozen=True)
class MdxNode:
    """One parsed element of an MDX expression.

    ``kind`` is one of ``call`` (``name(...)``), ``set`` (``{...}``), ``group``
    (``(...)``), ``ref`` (a member reference), ``number``, ``string``, ``name``
    (a bare identifier such as ``AND``), ``op``, ``param``, ``comma``,
    ``colon`` or ``error``. For a call, set or group, ``items`` are the elements
    between the brackets (commas and colons included) and ``inner`` is the span
    between the brackets.
    """

    kind: str
    start: int
    end: int
    text: str
    name: str = ""
    segments: tuple[MdxSegment, ...] = ()
    items: tuple["MdxNode", ...] = ()
    inner: tuple[int, int] = (-1, -1)

    def args(self) -> list[tuple["MdxNode", ...]]:
        """The items split at top-level commas (one tuple per argument)."""
        out: list[list[MdxNode]] = [[]]
        for item in self.items:
            if item.kind == "comma":
                out.append([])
            else:
                out[-1].append(item)
        return [tuple(a) for a in out]

    def has_top_level_comma(self) -> bool:
        return any(item.kind == "comma" for item in self.items)

    def walk(self) -> Iterator["MdxNode"]:
        """This node, then every nested node, in text order."""
        yield self
        for item in self.items:
            yield from item.walk()


@dataclass(frozen=True)
class MdxExpression:
    """An MDX expression parsed into nodes (see ``parse_mdx_expression``)."""

    text: str
    nodes: tuple[MdxNode, ...]
    has_error: bool

    def walk(self) -> Iterator[MdxNode]:
        for node in self.nodes:
            yield from node.walk()

    def enclosing(self, start: int, end: int) -> list[MdxNode]:
        """Calls, sets and groups whose brackets contain ``[start, end)``, outermost first."""
        chain: list[MdxNode] = []
        level: tuple[MdxNode, ...] = self.nodes
        while True:
            parent = next(
                (n for n in level
                 if n.items is not None and n.kind in ("call", "set", "group")
                 and n.inner[0] <= start and end <= n.inner[1]
                 and (n.start, n.end) != (start, end)),
                None,
            )
            if parent is None:
                return chain
            chain.append(parent)
            level = parent.items


_MAX_CACHED_MDX_EXPRESSION_BYTES = 1024
_MAX_CACHED_MDX_STATEMENT_BYTES = 8192


def _fits_cache_bytes(text: str, limit: int) -> bool:
    return len(text) <= limit and (
        text.isascii() or len(text.encode("utf-8")) <= limit
    )


def fits_statement_cache(mdx: str) -> bool:
    """Whether ``mdx`` is within the UTF-8 byte budget for statement caches."""
    return bool(mdx) and _fits_cache_bytes(mdx, _MAX_CACHED_MDX_STATEMENT_BYTES)


@_once_per_statement
def parse_mdx_expression(text: str) -> MdxExpression:
    """Parse an axis body or slicer content (a comma list is allowed).

    The text is parsed as the member set of a minimal ``SELECT {...} ON 0``
    statement. ``has_error`` is True when the grammar could not parse it; a
    caller deciding what a statement means must then refuse it rather than
    guess.
    """
    # The parsed nodes also own text slices. Limit the size of the input as
    # well as the number of entries so large expressions do not pin trees.
    if not text or _fits_cache_bytes(text, _MAX_CACHED_MDX_EXPRESSION_BYTES):
        return _cached_mdx_expression(text)
    return _parse_mdx_expression(text)


@lru_cache(maxsize=128)
def _cached_mdx_expression(text: str) -> MdxExpression:
    return _parse_mdx_expression(text)


def _parse_mdx_expression(text: str) -> MdxExpression:
    if not text or not text.strip():
        return MdxExpression(text=text or "", nodes=(), has_error=False)
    parser = _load_parser()
    wrapped = _EXPR_PREFIX + text + _EXPR_SUFFIX
    source = wrapped.encode("utf-8")
    root = _parse_source(parser, source).root_node
    offset = _CharOffsets(wrapped, len(_EXPR_PREFIX))
    outer = _expression_set_node(root)
    if outer is None:
        # The parse lost the wrapper set: keep whatever elements lie inside the
        # text, so a fail-closed caller can still see what was written.
        inside = tuple(
            n for n in (_expr_node(c, source, offset) for c in root.children)
            if n.start >= 0 and n.end <= len(text)
        )
        stray = tuple(
            n for top in (_expr_node(c, source, offset) for c in root.children)
            if top.kind == "error" for n in top.items
            if n.start >= 0 and n.end <= len(text)
        )
        return MdxExpression(text=text, nodes=inside + stray, has_error=True)
    nodes = tuple(
        _expr_node(c, source, offset) for c in _bracket_contents(outer)
    )
    return MdxExpression(text=text, nodes=nodes, has_error=bool(root.has_error))


class _CharOffsets:
    """Map tree-sitter byte offsets to character offsets in the parsed text."""

    def __init__(self, wrapped: str, prefix_chars: int) -> None:
        self._prefix = prefix_chars
        self._ascii = wrapped.isascii()
        if not self._ascii:
            table = []
            for idx, ch in enumerate(wrapped):
                table.extend([idx] * len(ch.encode("utf-8")))
            table.append(len(wrapped))
            self._table = table

    def __call__(self, byte_offset: int) -> int:
        char = byte_offset if self._ascii else self._table[byte_offset]
        return char - self._prefix


def _expression_set_node(root):
    """The ``{...}`` set wrapped around the expression, or None."""
    node = root
    for path in (("mdx_statement",), ("select_statement",), ("axis_list",),
                 ("axis_def",), ("axis_body",), ("axis_token",), ("set_literal",)):
        node = next((c for c in node.children if c.type in path), None)
        if node is None:
            return None
    return node


def _bracket_contents(node) -> list:
    """Children between the opening and closing bracket of a set/call/group."""
    kids = [c for c in node.children if c.type != "comment"]
    if node.type == "func_call":
        kids = kids[1:]  # the function name
    if kids and kids[0].type in ("(", "{"):
        kids = kids[1:]
    if kids and kids[-1].type in (")", "}"):
        kids = kids[:-1]
    return kids


def _expr_node(node, source: bytes, offset: _CharOffsets) -> MdxNode:
    if node.type == "axis_token" and node.named_child_count == 1:
        node = node.named_children[0]
    start, end = offset(node.start_byte), offset(node.end_byte)
    text = _node_text(node, source)
    kind = _TOKEN_KIND.get(node.type, "error")
    if kind == "ref":
        return MdxNode(kind, start, end, text, segments=_ref_segments(node, source, offset))
    if kind == "access":
        value = node.child_by_field_name("value")
        member = node.child_by_field_name("member")
        if value is None or member is None:
            return MdxNode("error", start, end, text, inner=(start, end))
        items = [_expr_node(value, source, offset)]
        items.extend(
            _expr_node(child, source, offset)
            for child in _named_children(node)
            if child.start_byte >= member.end_byte
        )
        return MdxNode(
            kind, start, end, text,
            name=_node_text(member, source),
            items=tuple(items),
        )
    if kind in ("call", "set", "group"):
        kids = [c for c in node.children if c.type != "comment"]
        name = _node_text(kids[0], source) if kind == "call" else ""
        opener = kids[1] if kind == "call" else kids[0]
        inner_start = offset(opener.end_byte)
        inner_end = offset(kids[-1].start_byte) if kids[-1].type in (")", "}") else end
        items = tuple(_expr_node(c, source, offset) for c in _bracket_contents(node))
        return MdxNode(kind, start, end, text, name=name, items=items,
                       inner=(inner_start, inner_end))
    if kind == "error":
        items = tuple(
            _expr_node(c, source, offset) for c in node.children if c.type != "comment"
        )
        return MdxNode(kind, start, end, text, items=items, inner=(start, end))
    return MdxNode(kind, start, end, text, name=text)


def _calc_expr_node(node, source: bytes, offset: _CharOffsets) -> MdxNode:
    """Convert calculated-body CST nodes into the evaluator's expression tree."""
    start, end = offset(node.start_byte), offset(node.end_byte)
    text = _node_text(node, source)
    if node.type in {
        "calc_expression", "calc_comparison_expression",
        "calc_additive_expression", "calc_multiplicative_expression",
        "calc_unary_expression", "calc_power_expression", "calc_power_operand", "calc_primary",
    }:
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        operator = node.child_by_field_name("operator")
        if left is not None and right is not None and operator is not None:
            return MdxNode(
                "binary", start, end, text,
                name=_node_text(operator, source),
                items=(
                    _calc_expr_node(left, source, offset),
                    _calc_expr_node(right, source, offset),
                ),
            )
        operand = node.child_by_field_name("operand")
        if operand is not None and operator is not None:
            return MdxNode(
                "unary", start, end, text,
                name=_node_text(operator, source),
                items=(_calc_expr_node(operand, source, offset),),
            )
        named = [child for child in _named_children(node)]
        if len(named) == 1:
            return _calc_expr_node(named[0], source, offset)
        return MdxNode("error", start, end, text)
    if node.type == "calc_call":
        function_name = node.child_by_field_name("func_name")
        name = _node_text(function_name, source) if function_name is not None else ""
        items: list[MdxNode] = []
        for child in node.children:
            if child is function_name:
                continue
            if child.type == "calc_expression":
                items.append(_calc_expr_node(child, source, offset))
            elif child.type == ",":
                items.append(MdxNode(
                    "comma", offset(child.start_byte), offset(child.end_byte), ",",
                ))
        return MdxNode("call", start, end, text, name=name, items=tuple(items))
    if node.type == "calc_ref_call":
        callee = node.child_by_field_name("callee")
        if callee is None:
            return MdxNode("error", start, end, text)
        parsed_callee = _calc_expr_node(callee, source, offset)
        if (
            parsed_callee.kind != "ref"
            or len(parsed_callee.segments) < 2
            or parsed_callee.segments[-1].kind != "ident"
        ):
            return MdxNode("error", start, end, text)
        method = parsed_callee.segments[-1]
        receiver_end = parsed_callee.segments[-2].end
        receiver = MdxNode(
            "ref",
            parsed_callee.start,
            receiver_end,
            parsed_callee.text[:receiver_end - parsed_callee.start],
            segments=parsed_callee.segments[:-1],
        )
        args = tuple(
            _calc_expr_node(child, source, offset)
            for child in _named_children(node)
            if child is not callee and child.type == "calc_expression"
        )
        return MdxNode("access", start, end, text, name=method.text,
                       items=(receiver, *args))
    if node.type == "calc_paren":
        items = tuple(
            _calc_expr_node(child, source, offset)
            if child.type == "calc_expression"
            else MdxNode(
                "comma" if child.type == "," else "colon",
                offset(child.start_byte), offset(child.end_byte),
                _node_text(child, source),
            )
            for child in node.children
            if child.type == "calc_expression" or child.type in (",", ":")
        )
        return MdxNode("group", start, end, text, items=items)
    if node.type == "calc_member_access":
        value = node.child_by_field_name("value")
        member = node.child_by_field_name("member")
        if value is None or member is None:
            return MdxNode("error", start, end, text)
        member_name = _node_text(member, source).casefold()
        items = [_calc_expr_node(value, source, offset)]
        items.extend(
            _calc_expr_node(child, source, offset)
            for child in _named_children(node)
            if child.start_byte >= member.end_byte
            and (child.type != "identifier" or member_name == "properties")
        )
        return MdxNode(
            "access", start, end, text,
            name=_node_text(member, source), items=tuple(items),
        )
    if node.type == "dotted_ref":
        return MdxNode(
            "ref", start, end, text,
            segments=_ref_segments(node, source, offset),
        )
    if node.type == "number":
        return MdxNode("number", start, end, text, name=text)
    if node.type == "identifier":
        return MdxNode("name", start, end, text, name=text)
    if node.type == "string_literal":
        return MdxNode("string", start, end, text, name=text)
    if node.type == "set_literal":
        return _expr_node(node, source, offset)
    return MdxNode("error", start, end, text)


def parse_mdx_calc_expression(text: str) -> MdxNode | None:
    """Return the parser-owned precedence tree for one calculated body."""
    if not text or not text.strip():
        return None
    prefix = "WITH MEMBER [Measures].[__parser_calc] AS "
    wrapped = prefix + text + " SELECT {} ON 0 FROM [__parser_calc]"
    source = wrapped.encode("utf-8")
    root = _parse_source(_load_parser(), source).root_node
    if root.has_error:
        return None

    def find_calc(node):
        if node.type == "with_member_def":
            return node.child_by_field_name("expression")
        for child in node.children:
            found = find_calc(child)
            if found is not None:
                return found
        return None

    expression = find_calc(root)
    if expression is None:
        return None
    offsets = _CharOffsets(wrapped, len(prefix))
    return _calc_expr_node(expression, source, offsets)


def _ref_segments(
    node,
    source: bytes,
    offset: _CharOffsets,
) -> tuple[MdxSegment, ...]:
    segments: list[MdxSegment] = []
    dotted = False
    for child in node.children:
        if child.type == ".":
            dotted = True
            continue
        if child.type == "bracket_name":
            segments.append(MdxSegment(
                "name", _bracket_body(_node_text(child, source)), dotted,
                offset(child.start_byte), offset(child.end_byte),
            ))
        elif child.type == "ampersand_key":
            for gc in child.children:
                if gc.type == "bracket_name":
                    segments.append(MdxSegment(
                        "key", _bracket_body(_node_text(gc, source)), dotted,
                        offset(child.start_byte), offset(child.end_byte),
                    ))
        elif child.type == "identifier":
            segments.append(MdxSegment(
                "ident", _node_text(child, source), dotted,
                offset(child.start_byte), offset(child.end_byte),
            ))
        dotted = False
    return tuple(segments)


# ---------------------------------------------------------------------------
# References: every member reference (and bare name) a text mentions
# ---------------------------------------------------------------------------

# Functions whose string argument is itself MDX (a member, set or tuple name).
_MDX_TEXT_FUNCTIONS = frozenset({"strtomember", "strtoset", "strtotuple", "strtovalue"})


@dataclass(frozen=True)
class MdxReference:
    """A member reference or bare name found in MDX text.

    ``node`` is a ``ref`` or ``name`` node. ``applied`` is True when a
    parenthesis follows it directly (``[Measures].Foo (...)`` — a call, not a
    member). References read from inside a single-quoted body or a
    StrToMember/StrToSet/StrToTuple/StrToValue string have node and segment
    spans rebased to the source text passed to the parser API.
    """

    node: MdxNode
    applied: bool = False
    declared: bool = False
    # The quote characters of the string literals the reference is written
    # inside, outermost first; empty for a reference in plain MDX.
    quotes: tuple[str, ...] = ()


def encode_for_reference(text: str, reference: MdxReference) -> str:
    """Escape *text* so it can replace *reference* where it is written.

    Inside a string literal the replacement must double that literal's quote;
    a literal nested in another is escaped for each level, innermost first.
    """
    for quote in reversed(reference.quotes):
        text = encode_mdx_string_body(text, quote)
    return text


@_once_per_statement
def expression_references(
    text: str,
    *,
    include_single_quoted_bodies: bool = True,
    require_valid: bool = False,
    require_valid_embedded: bool = False,
    include_strto_bodies: bool = True,
) -> list[MdxReference]:
    """Member references and bare names in an MDX expression, in text order.

    By default, the MDX inside a single-quoted body (``AS '[Measures].[a] * 2'``)
    and inside the string argument of StrToMember/StrToSet/StrToTuple/StrToValue
    is read too. Set ``include_single_quoted_bodies=False`` when the caller owns
    an expression rather than a calculated-member body; StrTo* string arguments
    remain parsed because those functions own their contents. With
    ``require_valid_embedded=True``, an owned string body that fails to parse
    raises ``ValueError`` instead of silently omitting its references.
    ``require_valid`` applies the same rule to the outer expression.
    Any other double-quoted string is data, never a reference.
    """
    parsed = parse_mdx_expression(text)
    if require_valid and parsed.has_error:
        raise ValueError("Invalid MDX expression")
    out: list[MdxReference] = []
    _collect_references(
        parsed.nodes,
        out,
        strto=False,
        position=_unmoved,
        include_single_quoted_bodies=include_single_quoted_bodies,
        require_valid_embedded=require_valid_embedded,
        include_strto_bodies=include_strto_bodies,
    )
    return out


def _unmoved(index: int) -> int:
    """The position map of text that is its own source."""
    return index


def _map_expression_node(node: MdxNode, position: Callable[[int], int]) -> MdxNode:
    """Return a node whose node and member-segment spans use the outer source."""
    if position is _unmoved:
        return node

    def mapped(index: int) -> int:
        return position(index) if index >= 0 else index

    return replace(
        node,
        start=mapped(node.start),
        end=mapped(node.end),
        segments=tuple(
            replace(segment, start=mapped(segment.start), end=mapped(segment.end))
            for segment in node.segments
        ),
        items=tuple(_map_expression_node(item, position) for item in node.items),
        inner=(mapped(node.inner[0]), mapped(node.inner[1])),
    )


def _map_expression(expression: MdxExpression, position: Callable[[int], int]) -> MdxExpression:
    """Return an expression whose node spans use the containing source."""
    return replace(
        expression,
        nodes=tuple(_map_expression_node(node, position) for node in expression.nodes),
    )


def _embedded_body(literal: str, start: int, position: Callable[[int], int]):
    """Parse one quoted body and map decoded character boundaries to the statement."""
    body = decode_mdx_string(literal)
    parsed = parse_mdx_expression(body)
    first = start + 1
    if len(body) == len(literal) - 2:
        return parsed, lambda index: position(first + index)

    # Both offsets of an escaped quote belong to the single decoded character.
    # Compose with the enclosing map for a body nested inside another string.
    boundaries = [position(first)]
    original = first
    for char in body:
        original += 2 if char == literal[0] else 1
        boundaries.append(position(original))
    return parsed, boundaries.__getitem__


def _collect_references(
    level,
    out: list[MdxReference],
    *,
    strto: bool,
    position: Callable[[int], int],
    include_single_quoted_bodies: bool,
    require_valid_embedded: bool,
    include_strto_bodies: bool,
    quotes: tuple[str, ...] = (),
) -> None:
    for i, node in enumerate(level):
        if node.kind in ("ref", "name"):
            nxt = level[i + 1] if i + 1 < len(level) else None
            applied = (
                node.kind == "ref" and nxt is not None and nxt.kind == "group"
                and nxt.start - node.end < 8
            )
            out.append(MdxReference(_map_expression_node(node, position), applied, quotes=quotes))
        elif node.kind == "string" and len(node.text) >= 2:
            quote = node.text[0]
            owned_body = (
                (quote == "'" and (
                    include_single_quoted_bodies or (strto and include_strto_bodies)
                ))
                or (quote == '"' and strto and include_strto_bodies)
            )
            if owned_body:
                inner, inner_position = _embedded_body(node.text, node.start, position)
                if require_valid_embedded and inner.has_error:
                    raise ValueError(
                        "An MDX string body could not be parsed, so its member "
                        "filters cannot be proven. The statement was refused "
                        "rather than run without them."
                    )
                _collect_references(
                    inner.nodes,
                    out,
                    strto=False,
                    position=inner_position,
                    include_single_quoted_bodies=include_single_quoted_bodies,
                    require_valid_embedded=require_valid_embedded,
                    include_strto_bodies=include_strto_bodies,
                    quotes=(*quotes, quote),
                )
        if node.items:
            _collect_references(
                node.items, out,
                strto=node.kind == "call" and node.name.lower() in _MDX_TEXT_FUNCTIONS,
                position=position,
                include_single_quoted_bodies=include_single_quoted_bodies and node.kind != "call",
                require_valid_embedded=require_valid_embedded,
                include_strto_bodies=include_strto_bodies,
                quotes=quotes,
            )


@_once_per_statement
def embedded_expressions(
    text: str,
    *,
    include_single_quoted_bodies: bool = True,
    require_valid_embedded: bool = False,
    rebase_spans: bool = False,
    calculated_body: bool = False,
) -> list[MdxExpression]:
    """*text* parsed, followed by every MDX expression embedded in it.

    Embedded MDX is the content of a single-quoted body and the string
    argument of StrToMember/StrToSet/StrToTuple/StrToValue (see
    ``expression_references``), read recursively, in text order.
    Calculated bodies may use operators defined by the calculation grammar.
    """
    out: list[MdxExpression] = []

    def _add(expr: MdxExpression, position: Callable[[int], int]) -> None:
        out.append(_map_expression(expr, position) if rebase_spans else expr)
        _scan(expr.nodes, strto=False, position=position, quoted_bodies=include_single_quoted_bodies)

    def _scan(level, *, strto: bool, position: Callable[[int], int], quoted_bodies: bool) -> None:
        for node in level:
            if node.kind == "string" and len(node.text) >= 2:
                quote = node.text[0]
                owned_body = (
                    (quote == "'" and (quoted_bodies or strto))
                    or (quote == '"' and strto)
                )
                if owned_body:
                    inner, inner_position = _embedded_body(node.text, node.start, position)
                    if inner.has_error and calculated_body and quote == "'" and not strto:
                        body = inner.text
                        calculation = parse_mdx_calc_expression(body)
                        if calculation is not None and all(part.kind != "error" for part in calculation.walk()):
                            inner = MdxExpression(body, (calculation,), has_error=False)
                    if require_valid_embedded and inner.has_error:
                        raise ValueError(
                            "An MDX string body could not be parsed, so its member "
                            "filters cannot be proven. The statement was refused "
                            "rather than run without them."
                        )
                    _add(inner, inner_position)
            if node.items:
                _scan(
                    node.items,
                    strto=node.kind == "call" and node.name.lower() in _MDX_TEXT_FUNCTIONS,
                    position=position,
                    quoted_bodies=quoted_bodies and node.kind != "call",
                )

    _add(parse_mdx_expression(text), _unmoved)
    return out


@_once_per_statement
def statement_expression_nodes(mdx: str) -> tuple[MdxNode, ...] | None:
    """Return parsed expression nodes with spans in a complete MDX statement.

    Axis bodies, WHERE items, and WITH calculation bodies share the same
    expression parser. Single-quoted bodies are opened only for WITH bodies;
    StrTo* calls retain ownership of their string arguments in every context.
    ``None`` means the statement grammar could not produce a complete MDX tree.
    """
    if not mdx:
        return ()
    source = mdx.encode("utf-8")
    root = _parse_source(_load_parser(), source).root_node
    if root.has_error or not any(
        child.type in {"mdx_statement", "drillthrough_statement"}
        for child in root.children
    ):
        return None

    offset = _CharOffsets(mdx, 0)
    nodes: list[MdxNode] = []

    def _walk(node) -> None:
        if node.type == "where_clause":
            # A bare slicer reference has no enclosing where_item.
            bare = next((child for child in node.named_children if child.type == "dotted_ref"), None)
            if bare is not None:
                nodes.append(_expr_node(bare, source, offset))
                return
        if node.type in {"axis_body", "where_item", "calc_expression"}:
            expression_text = _node_text(node, source)
            start = offset(node.start_byte)
            for expression in embedded_expressions(
                expression_text,
                include_single_quoted_bodies=node.type == "calc_expression",
                require_valid_embedded=True,
                rebase_spans=True,
                calculated_body=node.type == "calc_expression",
            ):
                nodes.extend(
                    _map_expression(expression, lambda index: start + index).nodes
                )
            return
        for child in node.children:
            _walk(child)

    _walk(root)
    return tuple(nodes)


@_once_per_statement
def statement_axis_nodes(mdx: str) -> tuple[MdxNode, ...] | None:
    """Return nodes from statement axes with spans in the full source text.

    This is the statement-level counterpart to :func:`parse_mdx_expression`.
    It keeps query and subselect axis positions tied to their owning CST nodes,
    and includes MDX bodies owned by StrTo* calls. ``None`` means the input is
    not a clean parsed MDX statement.
    """
    if not mdx:
        return None
    source = mdx.encode("utf-8")
    root = _parse_source(_load_parser(), source).root_node
    if root.has_error or not any(
        child.type in {"mdx_statement", "drillthrough_statement"}
        for child in root.children
    ):
        return None

    offset = _CharOffsets(mdx, 0)
    nodes: list[MdxNode] = []

    def _walk(node) -> None:
        if node.type == "axis_body":
            axis_start = offset(node.start_byte)
            axis_text = _node_text(node, source)
            for expression in embedded_expressions(
                axis_text,
                include_single_quoted_bodies=False,
                require_valid_embedded=True,
                rebase_spans=True,
            ):
                nodes.extend(_map_expression(expression, lambda index: axis_start + index).nodes)
            return
        for child in node.children:
            _walk(child)

    _walk(root)
    return tuple(nodes)


@_once_per_statement
def statement_references(
    mdx: str, *, include_strto_bodies: bool = True,
) -> tuple[MdxReference, ...]:
    """Member references and bare names anywhere in a statement, in text order.

    Axes, slicer, subselects and WITH bodies are all read, including the MDX
    inside single-quoted bodies and StrTo* string arguments (see
    ``expression_references``). Names of called functions are not references.
    """
    if not mdx:
        return ()
    # Process-local LRU cache owned by ts_mdx_parser. Keyed by (mdx,
    # include_strto_bodies); pure syntax scan with no tenant/user state.
    # Bounded by entry count (64) and UTF-8 bytes (_MAX_CACHED_MDX_STATEMENT_BYTES)
    # so large requests bypass the cache and are never retained across calls.
    # No TTL/invalidation needed; resets on process restart.
    include_strto = bool(include_strto_bodies)
    if fits_statement_cache(mdx):
        return _cached_statement_references(mdx, include_strto)
    return _statement_references(mdx, include_strto)


@lru_cache(maxsize=64)
def _cached_statement_references(
    mdx: str, include_strto_bodies: bool,
) -> tuple[MdxReference, ...]:
    return _statement_references(mdx, include_strto_bodies)


# Expression nodes outside an axis body or slicer item, as error recovery can
# leave them; their references are read like any other expression.
_STRAY_EXPRESSION_TYPES = frozenset({
    "axis_token", "func_call", "set_literal", "paren_group", "member_access",
})


def _statement_references(
    mdx: str, include_strto_bodies: bool,
) -> tuple[MdxReference, ...]:
    """Read declarations and names from the statement tree, and every
    expression through the expression reader (``_collect_references``), so
    StrTo* strings and quoted bodies are read by one rule everywhere."""
    parser = _load_parser()
    source = mdx.encode("utf-8")
    offset = _CharOffsets(mdx, 0)
    out: list[MdxReference] = []

    def _collect(nodes: tuple[MdxNode, ...]) -> None:
        _collect_references(
            nodes,
            out,
            strto=False,
            position=_unmoved,
            include_single_quoted_bodies=True,
            require_valid_embedded=False,
            include_strto_bodies=include_strto_bodies,
        )

    def _declared(node, child) -> bool:
        name_field = node.child_by_field_name("name")
        return (
            node.type in ("with_member_def", "with_set_def")
            and name_field is not None
            and child.start_byte == name_field.start_byte
            and child.end_byte == name_field.end_byte
        )

    def _visit(node) -> None:
        kids = [c for c in node.children if c.type != "comment"]
        for i, child in enumerate(kids):
            if child.type in ("axis_body", "where_item"):
                _collect(tuple(
                    _expr_node(c, source, offset) for c in child.children if c.type != "comment"
                ))
            elif child.type in _STRAY_EXPRESSION_TYPES:
                _collect((_expr_node(child, source, offset),))
            elif child.type.startswith("calc_"):
                _collect((_calc_expr_node(child, source, offset),))
            elif child.type == "dotted_ref":
                nxt = kids[i + 1] if i + 1 < len(kids) else None
                out.append(MdxReference(
                    _expr_node(child, source, offset),
                    applied=nxt is not None and nxt.type in ("paren_group", "calc_paren"),
                    declared=_declared(node, child),
                ))
            elif child.type == "identifier":
                out.append(MdxReference(
                    _expr_node(child, source, offset), declared=_declared(node, child),
                ))
            elif child.type != "string_literal":
                # A string outside an expression (a member property value) is data.
                _visit(child)

    _visit(_parse_source(parser, source).root_node)
    return tuple(out)
