"""Row-security enforcement for the query router.

The shared compiler also serves the model-service preview. Source rendering
belongs to the query-router SQL boundary.
"""
from shared.security import (
    CompiledPredicate,
    Principal,
    RowSecurityCompileError,
    RowSecurityDialectError,
    compile_row_security,
    has_active_rules,
)
from src.rewrite.dialects import render_predicate_for_dialect

__all__ = [
    "CompiledPredicate",
    "Principal",
    "RowSecurityCompileError",
    "RowSecurityDialectError",
    "compile_row_security",
    "has_active_rules",
    "render_predicate_for_dialect",
]
