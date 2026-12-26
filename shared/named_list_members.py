"""Member-value policies shared by list preview, refresh and execution."""
from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
import math
import re
from typing import Any

import sqlglot
from sqlglot import exp

from shared.semantic.hierarchy_resolver import BLANK_MEMBER

_NUMBER_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", re.ASCII)


def normalize_number_member(value: Any) -> int | float | str:
    """Validate a numeric SQL literal and keep its exact value in JSON."""
    if isinstance(value, bool):
        raise ValueError("boolean value")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite value")
        return value
    if not isinstance(value, (str, Decimal)):
        raise ValueError("non-numeric value")
    text = str(value)
    if not _NUMBER_TEXT.fullmatch(text):
        raise ValueError("non-numeric value")
    try:
        return int(text)
    except ValueError:
        try:
            number = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError("non-numeric value") from exc
        # Retain the finite range accepted by the SQL list renderer. The
        # conversion is a range check only; JSON receives the exact decimal.
        if not math.isfinite(float(number)):
            raise ValueError("non-finite value")
        return str(number)


def require_complete_list_result(
    rows: list[Any],
    *,
    query: str | exp.Expression,
    builder_type: str,
    member_cap: int,
    truncated: bool = False,
) -> None:
    """Retain the saved overflow probe's bound on every serving surface.

    Top N's LIMIT defines membership. Other builders' outer LIMIT is cap+1,
    so even a larger current cap cannot make that saved probe complete.
    Check raw rows before deduplication: a repeated sentinel still means
    later distinct members might have been omitted.
    """
    if truncated:
        raise ValueError("returned incomplete membership. Reduce the set or report filters and retry.")
    tree = sqlglot.parse_one(query, read="postgres") if isinstance(query, str) else query
    limit = tree.args.get("limit") if tree is not None else None
    if builder_type != "topN" and limit is not None and limit.expression.is_int:
        member_cap = min(member_cap, int(limit.expression.this) - 1)
    if len(rows) > member_cap:
        raise ValueError(
            f"exceeds the member cap ({member_cap}). Reduce the set or report filters, "
            "or save it with a larger configured cap and redeploy."
        )


def mdx_member_value(value: Any) -> str:
    """The established MDX axis identity, preserving a literal string None."""
    if value is None:
        return BLANK_MEMBER
    text = str(value)
    return BLANK_MEMBER if text == "" else text


def query_member_values(rows: Iterable[Any], *, include_null: bool = False) -> list[Any]:
    """Read the member column, optionally retaining the NULL member."""
    values = []
    for row in rows:
        if isinstance(row, dict) and row:
            value = next(iter(row.values()))
        elif isinstance(row, (list, tuple)) and row:
            value = row[0]
        else:
            continue
        if value is not None or include_null:
            values.append(value)
    return values


def distinct_list_members(
    values: Iterable[Any], *, include_null: bool = False, numeric: bool = False,
) -> list[Any]:
    """Keep returned identities distinct, including NULL when requested."""
    members = []
    seen: set[str | Decimal | None] = set()
    for value in values:
        if value is None and not include_null:
            continue
        key = None if value is None else (Decimal(str(value)) if numeric else str(value))
        if key not in seen:
            seen.add(key)
            members.append(value)
    return members


def query_list_members(rows: Iterable[Any], *, data_type: str) -> list[Any]:
    values = query_member_values(rows, include_null=True)
    if data_type == "number":
        return distinct_list_members(
            (None if value is None else normalize_number_member(value) for value in values),
            include_null=True, numeric=True,
        )
    return distinct_list_members(values, include_null=True)
