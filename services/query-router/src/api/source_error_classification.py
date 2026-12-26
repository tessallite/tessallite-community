"""Classification of source execution errors: missing relations and columns, and row-security failures that must not disclose columns (Bug-10470: split out of ``routes``)."""
from __future__ import annotations

from shared.source_table_probe import is_source_table_not_found_error
from src.security import CompiledPredicate

import re
from typing import Any


def _is_missing_relation_error(exc: Exception) -> bool:
    """Require a driver report that establishes a missing relation."""
    return is_source_table_not_found_error(exc)


def _extract_missing_relation_name(exc: Exception) -> str | None:
    """Extract the relation/table name from a missing-relation error, for logs only.

    PostgreSQL:  relation "schema.table" does not exist
    BigQuery:    Not found: Table project:dataset.table
    """
    text = str(exc)
    m = re.search(r'relation "([^"]+)" does not exist', text, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r'Not found:.*?Table\s+(\S+)', text, re.IGNORECASE)
    if m:
        return m.group(1)
    return None


def _is_missing_column_error(exc: Exception) -> bool:
    """True for a source error reporting an unknown COLUMN.

    Mirrors ``_is_missing_relation_error`` for the column case.
    """
    text = str(exc).lower()
    return 'column "' in text and '" does not exist' in text


_MISSING_COLUMN_RE = re.compile(r'column "([^"]+)" does not exist', re.IGNORECASE)
_AMBIGUOUS_COLUMN_RE = re.compile(r'column reference "([^"]+)" is ambiguous', re.IGNORECASE)


def _extract_missing_column_name(exc: Exception) -> str | None:
    """Extract the column name from a missing-column source error."""
    match = _MISSING_COLUMN_RE.search(str(exc))
    if not match:
        return None
    name = match.group(1).strip()
    # PostgreSQL may qualify it (``t.region_code``); the security predicate
    # records the bare column, so compare on the last segment.
    return name.rsplit(".", 1)[-1] if name else None


def _rls_scope_failure(exc: Exception, bound: Any, decision: Any) -> bool:
    """True when active row security could not be applied inside a subquery
    or CTE the caller wrote (Bug-7034).

    The security predicate is written with the security column's name, so a
    caller scope that does not return that column fails as "column does not
    exist", and a scope with two relations exposing it fails as "ambiguous".
    Both are fail-closed refusals about the statement's shape, not a broken
    rule.
    """
    compiled = getattr(decision, "security_compiled", None)
    if compiled is None or not _owner_src_security.has_active_rules(compiled):
        return False
    logical = getattr(bound, "logical_query", None)
    if not getattr(logical, "has_complex_sql", False):
        return False
    from shared.error_sanitizer import _sqlstate_of

    code = _sqlstate_of(exc)
    if code == "42702":
        # Bug-11201: only the SECURITY column's ambiguity is a scope refusal.
        # Ambiguity among the caller's own columns is the caller's statement;
        # it keeps the generic source-error mapping (and its message).
        ambiguous = match.group(1).strip().lower() if (
            match := _AMBIGUOUS_COLUMN_RE.search(str(exc))
        ) else ""
        return bool(ambiguous) and ambiguous in {
            str(c).rsplit(".", 1)[-1].lower()
            for c in (getattr(compiled, "security_dimension_columns", ()) or ())
        }
    return _rls_column_disclosure_guard(exc, compiled)


def _rls_column_disclosure_guard(
    exc: Exception, compiled_rls: "CompiledPredicate | None",
) -> bool:
    """True when a source error would disclose a ROW-SECURITY column (Bug-9745).

    A row-security rule whose ``dimension_path`` names a column the source does
    not have compiles cleanly — ``_path_to_column`` validates the SHAPE of the
    path, never its existence — so the predicate reaches the database and comes
    back as ``column "nonexistent_dimension_xyz" does not exist``. Returned
    verbatim, that hands any caller the internal name from a SECURITY rule.
    Live-reproduced as a 502 whose body was exactly that driver text.

    This is no longer what stops the disclosure — ``client_safe_error`` returns
    a fixed message for every source fault, so no column name reaches a caller
    by any route. What this guard still decides is WHICH fault the caller is
    told about: a broken row-security rule is a 422 with the misconfiguration
    contract and a remedy an administrator can act on, not a generic 502 that
    reads like the source is down. It is deliberately narrow, matching only the
    compiled predicate's own security columns.
    """
    if compiled_rls is None or not _owner_src_security.has_active_rules(compiled_rls):
        return False
    if not _is_missing_column_error(exc):
        return False
    missing = (_extract_missing_column_name(exc) or "").lower()
    if not missing:
        return False
    return missing in {
        str(c).rsplit(".", 1)[-1].lower()
        for c in (getattr(compiled_rls, "security_dimension_columns", ()) or ())
    }


import src.security as _owner_src_security
