"""PostgreSQL mathematical syntax corrections for the pinned SQLGlot version."""
from __future__ import annotations

from sqlglot import exp
from sqlglot.dialects.postgres import Postgres
from sqlglot.tokens import TokenType

_registered = False
_original_unary = Postgres.Parser._parse_unary


def _mathematical_unary(parser):
    if type(parser.dialect) is Postgres and parser._curr is not None:
        token = parser._curr
        constructor = None
        if is_absolute_operator(parser._tokens, parser._index):
            # Only the admitted operator form; @name stays a model parameter.
            constructor = exp.Abs
        elif token.token_type is TokenType.PIPE_SLASH:
            constructor = exp.Sqrt
        elif token.token_type is TokenType.DPIPE_SLASH:
            constructor = exp.Cbrt
        if constructor is not None:
            parser._advance()
            return parser.expression(constructor(this=parser._parse_term()))
    return _original_unary(parser)


def register_mathematical_patches() -> None:
    global _registered
    if _registered:
        return
    Postgres.Parser._parse_unary = _mathematical_unary
    _registered = True


def is_absolute_operator(tokens, index: int, dialect: str = "postgres") -> bool:
    if dialect not in {"postgres", "postgresql"} or not 0 <= index < len(tokens):
        return False
    token = tokens[index]
    if token.token_type is not TokenType.PARAMETER or token.text != "@" or index + 1 >= len(tokens):
        return False
    operand = tokens[index + 1]
    following = tokens[index + 2] if index + 2 < len(tokens) else None
    function_operand = (
        operand.token_type in {TokenType.VAR, TokenType.IDENTIFIER}
        and following is not None and following.token_type is TokenType.L_PAREN
    )
    # A following call is unambiguous even when its name touches the operator.
    return operand.token_type is TokenType.L_PAREN or function_operand or (
        operand.start > token.end + 1
        and operand.token_type is not TokenType.VAR
    )
