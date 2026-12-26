"""Duplicate result-column naming: one policy, no source access.

The source executor renames the k-th repeat of a column ``name`` to
``name_k`` so a row keeps every value. Consumers that only need the names
(the JDBC gateway's Describe) read the same policy
here without importing the execution module.
"""
from __future__ import annotations


def _repeat_name(name: str, start: int, taken) -> tuple[str, int]:
    """The name of a repeat of ``name``: ``name_k`` for the first k from
    ``start`` that no column of the result already carries."""
    k = start
    while f"{name}_{k}" in taken:
        k += 1
    return f"{name}_{k}", k


def _disambiguate_columns(
    rows: list[dict], columns: list[str], raw_records: list | None = None,
) -> tuple[list[dict], list[str]]:
    """Disambiguate duplicate column names so ``dict`` conversion keeps all values.

    Bug-AGG-001: ``SELECT MIN(x), MAX(x)`` yields two ``x`` columns; a plain
    ``dict(record)`` silently drops the first. A repeat of ``x`` is named
    ``x_1``, ``x_2``, ..., skipping any name the result already carries, so
    every position keeps a name of its own. When *raw_records* (rows read by
    position) is supplied, values are re-read positionally so no value is
    lost; otherwise the (already dict-collapsed) rows are returned with a
    de-duplicated column list. Returns ``(rows, columns)``.
    """
    taken = set(columns)
    next_repeat: dict[str, int] = {}
    out_cols: list[str] = []
    has_dups = False
    for name in columns:
        if name in next_repeat:
            renamed, k = _repeat_name(name, next_repeat[name], taken)
            taken.add(renamed)
            out_cols.append(renamed)
            next_repeat[name] = k + 1
            has_dups = True
        else:
            out_cols.append(name)
            next_repeat[name] = 1
    if not has_dups:
        return rows, columns
    if raw_records is not None:
        rebuilt = [
            {out_cols[i]: rec[i] for i in range(len(out_cols))}
            for rec in raw_records
        ]
        return rebuilt, out_cols
    return rows, out_cols


def disambiguate_column_names(columns: list[str]) -> list[str]:
    """Apply the shared executor's duplicate-column naming policy to labels.

    Metadata-only consumers use the same positional names as PostgreSQL query
    results without needing to manufacture rows or duplicate the policy.
    """
    return _disambiguate_columns([], columns)[1]
