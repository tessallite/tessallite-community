"""Declared parameter identity shared by authoring and compilation."""
from __future__ import annotations

import re

# A declared parameter name must be ``@`` + a leading letter/underscore +
# word characters so the query-router lexer recognises ``@name`` as a single
# placeholder span and binds it unambiguously (Bug-1105 / F-029-05).
_PARAM_NAME_RE = re.compile(r"^@[A-Za-z_]\w*$")


def validate_parameter_name(v: str) -> str:
    # ``@`` then a leading letter/underscore then word characters, so the
    # query-router's sqlglot lexer always recognises ``@name`` as a single
    # placeholder span and binds it unambiguously (Bug-1105 / F-029-05).
    if len(v) > 128:
        raise ValueError("Parameter name must be at most 128 characters")
    if not _PARAM_NAME_RE.fullmatch(v):
        raise ValueError(
        "Parameter name must be '@' followed by a letter or underscore "
        "and then letters, digits, or underscores (e.g. '@region')"
        )
    return v

