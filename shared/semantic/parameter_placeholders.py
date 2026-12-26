"""Token-level recognition of model parameter and named object placeholders."""
from __future__ import annotations

import sqlglot
from sqlglot.tokens import TokenType

from shared.sqlglot_math import is_absolute_operator


def placeholder_spans(sql: str, dialect: str) -> list[tuple[int, int, str]]:
    """Return the ``@name`` placeholder spans the sqlglot lexer recognises.

    Each entry is ``(start, end_exclusive, name)`` where ``name`` includes the
    leading ``@`` and ``sql[start:end_exclusive]`` is the exact placeholder
    text. A placeholder is an ``@`` ``PARAMETER`` token immediately followed by
    its name: a ``VAR`` (``@name``) or, Bug-10444, a quoted ``IDENTIFIER``
    (``@"Top 10 Channels"``, name ``@Top 10 Channels``). A ``@name`` lexeme
    inside a string literal or an identifier is captured in a single
    ``STRING`` / identifier token by the lexer and never appears here, so it
    is left untouched (Bug-1105).

    Unambiguous PostgreSQL absolute-value operators such as ``@ -5`` and
    ``@ (amount)`` are not placeholders. Adjacent names retain the existing
    parameter/list namespace. Unrecognized named shapes such as ``@1`` and
    ``@ name`` are still returned for the caller's unknown-placeholder refusal.
    Only ``@`` is considered; ``$`` parameters are not placeholders here.
    """
    tokens = sqlglot.Dialect.get_or_raise(dialect).tokenize(sql)
    spans: list[tuple[int, int, str]] = []
    for i, tok in enumerate(tokens):
        if tok.token_type is not TokenType.PARAMETER or tok.text != "@":
            continue
        # ``tok.end`` is the inclusive offset of the ``@`` character.
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        adjacent = nxt is not None and nxt.start == tok.end + 1
        if is_absolute_operator(tokens, i, dialect):
            continue
        if adjacent and nxt.token_type in (TokenType.VAR, TokenType.IDENTIFIER):
            # For a quoted IDENTIFIER, ``nxt.end`` is the closing quote, so
            # the span covers the whole ``@"..."`` text.
            spans.append((tok.start, nxt.end + 1, f"@{nxt.text}"))
        elif adjacent:
            spans.append((tok.start, nxt.end + 1, sql[tok.start:nxt.end + 1]))
        else:
            spans.append((tok.start, tok.end + 1, "@"))
    return spans
