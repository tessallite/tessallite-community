"""Pocket predicate implication shared by routing and candidate planning."""
from __future__ import annotations

from typing import Any


def _query_narrows_into_pocket(
    pocket_op: str, pocket_val: Any, query_op: str, query_val: Any,
    *, pocket_escape: str | None = None, query_escape: str | None = None,
) -> bool:
    # ---------------------------------------------------------------
    # Bug-6988: is_null / is_not_null are value-independent predicates.
    # is_null ⊆ is_null (trivially); nothing else implies is_null.
    # Any definite-value predicate (eq, in, between, gt, ...) implies
    # is_not_null because the value exists.
    # ---------------------------------------------------------------
    if pocket_op == "is_null":
        return query_op == "is_null"
    if pocket_op == "is_not_null":
        # Any definite-value filter (eq, in, between, gt, gte, lt, lte,
        # neq, not_in, like, not_like) or is_not_null itself implies
        # IS NOT NULL — the row has a value.
        return query_op != "is_null"
    # A query with is_null/is_not_null cannot narrow into a value-based
    # pocket predicate (eq/in/between/range/neq/like).
    if query_op in ("is_null", "is_not_null"):
        return False

    if pocket_op == query_op:
        if pocket_op == "in":
            p = set(pocket_val or [])
            q = set(query_val or [])
            return bool(q) and q.issubset(p)
        if pocket_op == "between":
            if not (isinstance(pocket_val, (list, tuple)) and len(pocket_val) == 2
                    and isinstance(query_val, (list, tuple)) and len(query_val) == 2):
                return False
            # Bug-6105: use the type-safe comparison helper. Raw ``<=`` on a
            # mixed-type pair (e.g. numeric pocket bound vs string query bound)
            # raises an uncaught TypeError that fails the whole user query
            # instead of treating the pocket as non-narrowing and falling back
            # to source. ``_gte`` returns False on a TypeError.
            return _gte(query_val[0], pocket_val[0]) and _gte(pocket_val[1], query_val[1])
        if pocket_op in ("gt", "gte"):
            return _gte(query_val, pocket_val)
        if pocket_op in ("lt", "lte"):
            return _gte(pocket_val, query_val)
        # Bug-7929 Cluster E: not_in same-op requires pocket set is a subset
        # of query set (pocket excludes fewer values than query).
        if pocket_op == "not_in" and isinstance(pocket_val, list) and isinstance(query_val, list):
            return set(pocket_val).issubset(set(query_val))
        if pocket_op in ("like", "not_like"):
            return pocket_val == query_val and pocket_escape == query_escape
        return pocket_val == query_val

    # eq narrows into any containing range/set on the same column.
    if query_op == "eq":
        if pocket_op == "in":
            return query_val in (pocket_val or [])
        if pocket_op == "gt":
            return _as_comparable(query_val) is not None and _gt(query_val, pocket_val)
        if pocket_op == "gte":
            return _as_comparable(query_val) is not None and _gte(query_val, pocket_val)
        if pocket_op == "lt":
            return _as_comparable(query_val) is not None and _gt(pocket_val, query_val)
        if pocket_op == "lte":
            return _as_comparable(query_val) is not None and _gte(pocket_val, query_val)
        if pocket_op == "between" and isinstance(pocket_val, (list, tuple)) and len(pocket_val) == 2:
            return _gte(query_val, pocket_val[0]) and _gte(pocket_val[1], query_val)
        # Bug-6988: eq(Y) narrows into neq(X) when Y != X.
        # Database equality, including accents, cannot be inferred by folding
        # text. Unknown text inequality declines this optional acceleration.
        if pocket_op == "neq":
            return _as_comparable(query_val) is not None and _exclusion_values_are_distinct(query_val, pocket_val)
        # Bug-6988: eq(Y) narrows into not_in(L) when Y not in L.
        if pocket_op == "not_in" and isinstance(pocket_val, list):
            return all(_exclusion_values_are_distinct(query_val, v) for v in pocket_val)

    # in narrows into a containing in/between/range/eq.
    if query_op == "in" and isinstance(query_val, list):
        if pocket_op == "in":
            return set(query_val).issubset(set(pocket_val or []))
        if pocket_op == "between" and isinstance(pocket_val, (list, tuple)) and len(pocket_val) == 2:
            return all(_gte(v, pocket_val[0]) and _gte(pocket_val[1], v) for v in query_val)
        # Bug-7929 Cluster A Case 1: in([V]) narrows into eq(V) when list is
        # a single element equal to the pocket value.
        if pocket_op == "eq":
            return len(query_val) == 1 and query_val[0] == pocket_val
        # Bug-7929 Cluster A Cases 2-5: in(L) narrows into range pockets when
        # every element satisfies the bound.
        if pocket_op == "gt":
            return bool(query_val) and all(
                _as_comparable(v) is not None and _gt(v, pocket_val) for v in query_val
            )
        if pocket_op == "gte":
            return bool(query_val) and all(
                _as_comparable(v) is not None and _gte(v, pocket_val) for v in query_val
            )
        if pocket_op == "lt":
            return bool(query_val) and all(
                _as_comparable(v) is not None and _gt(pocket_val, v) for v in query_val
            )
        if pocket_op == "lte":
            return bool(query_val) and all(
                _as_comparable(v) is not None and _gte(pocket_val, v) for v in query_val
            )
        # Bug-6988: in(L) narrows into not_in(M) when no element of L is in M.
        if pocket_op == "not_in" and isinstance(pocket_val, list):
            return all(
                _exclusion_values_are_distinct(v, excluded)
                for v in query_val for excluded in pocket_val
            )
        # Bug-6988: in(L) narrows into neq(X) when X not in L.
        if pocket_op == "neq":
            return all(_exclusion_values_are_distinct(pocket_val, v) for v in query_val)

    # Bug-7929 Cluster B: between(a,b) narrows into range/eq pockets.
    if query_op == "between" and isinstance(query_val, (list, tuple)) and len(query_val) == 2:
        # Case 6: degenerate between into eq — a == b == V.
        if pocket_op == "eq":
            return query_val[0] == query_val[1] == pocket_val
        # Case 7: between(a,b) into gt(V) — the lower bound a > V.
        if pocket_op == "gt":
            return _gt(query_val[0], pocket_val)
        # Case 8: between(a,b) into gte(V) — the lower bound a >= V.
        if pocket_op == "gte":
            return _gte(query_val[0], pocket_val)
        # Case 9: between(a,b) into lt(V) — the upper bound b < V.
        if pocket_op == "lt":
            return _gt(pocket_val, query_val[1])
        # Case 10: between(a,b) into lte(V) — the upper bound b <= V.
        if pocket_op == "lte":
            return _gte(pocket_val, query_val[1])

    # Bug-7929 Cluster C: cross-operator narrowing into pocket neq(V).
    if pocket_op == "neq":
        # Case 11: not_in(L) narrows into neq(V) when V is in L (exact match).
        # NOTE: must use exact membership. The accepting polarity
        # requires conservative collation handling: under CS collation, 'X' and
        # 'x' are distinct values; folded membership would accept a pocket missing 'X' rows
        # when the query only excludes 'x'. Exact membership is safe under both
        # CS (precise match) and CI (CI exclusion is a superset of exact).
        if query_op == "not_in" and isinstance(query_val, list):
            return pocket_val in query_val
        # Case 12: between(a,b) narrows into neq(V) when V < a or V > b
        # (the excluded value is outside the query range).
        if query_op == "between" and isinstance(query_val, (list, tuple)) and len(query_val) == 2:
            return _gt(query_val[0], pocket_val) or _gt(pocket_val, query_val[1])
        # Case 13: gt(X) narrows into neq(V) when V <= X (excluded value
        # is at or below the lower bound, so all results != V).
        if query_op == "gt":
            return _gte(query_val, pocket_val)
        # Case 14: gte(X) narrows into neq(V) when V < X.
        if query_op == "gte":
            return _gt(query_val, pocket_val)
        # Case 15: lt(X) narrows into neq(V) when V >= X.
        if query_op == "lt":
            return _gte(pocket_val, query_val)
        # Case 16: lte(X) narrows into neq(V) when V > X.
        if query_op == "lte":
            return _gt(pocket_val, query_val)

    # Bug-7929 Cluster D: range/between into pocket not_in(L).
    if pocket_op == "not_in" and isinstance(pocket_val, list):
        # Case 17: between(a,b) — every excluded value must be outside [a,b].
        if query_op == "between" and isinstance(query_val, (list, tuple)) and len(query_val) == 2:
            return all(
                _gt(query_val[0], v) or _gt(v, query_val[1]) for v in pocket_val
            )
        # Case 18: gt(X) — every excluded value v must satisfy v <= X.
        if query_op == "gt":
            return all(_gte(query_val, v) for v in pocket_val)
        # Case 19: gte(X) — every excluded value v must satisfy v < X.
        if query_op == "gte":
            return all(_gt(query_val, v) for v in pocket_val)
        # Case 20: lt(X) — every excluded value v must satisfy v >= X.
        if query_op == "lt":
            return all(_gte(v, query_val) for v in pocket_val)
        # Case 21: lte(X) — every excluded value v must satisfy v > X.
        if query_op == "lte":
            return all(_gt(v, query_val) for v in pocket_val)

    # Tightening a range.
    if pocket_op == "gt" and query_op in ("gt", "gte"):
        return _gte(query_val, pocket_val) if query_op == "gt" else _gt(query_val, pocket_val)
    if pocket_op == "gte" and query_op in ("gt", "gte"):
        return _gte(query_val, pocket_val)
    if pocket_op == "lt" and query_op in ("lt", "lte"):
        return _gte(pocket_val, query_val) if query_op == "lt" else _gt(pocket_val, query_val)
    if pocket_op == "lte" and query_op in ("lt", "lte"):
        return _gte(pocket_val, query_val)

    # Equality can match a different set of rows from a pattern predicate
    # with identical text because of padding, collation, or pattern escapes.
    return False


def _exclusion_values_are_distinct(a: Any, b: Any) -> bool:
    """Prove exclusion inequality without guessing database text semantics.

    No per-column equality/collation proof is available here. A different
    Python string, including a different casefold, cannot prove that the source
    excluded no needed row. Exact predicate/set containment stays legal above.
    """
    if isinstance(a, str) or isinstance(b, str):
        return False
    try:
        return a != b
    except TypeError:
        return False


def _as_comparable(val: Any) -> Any:
    if isinstance(val, (int, float, str)):
        return val
    return None


# ---------------------------------------------------------------------------
# F-005-07 / Bug-7933 (re-graded CRITICAL): collation-safe ordering guard.
# ---------------------------------------------------------------------------
# Every ordering-based cross-operator narrowing check (gt/gte/lt/lte, range
# tightening, BETWEEN-into-range, range-into-neq/not_in) funnels through _gt /
# _gte below. Those compare with Python's ``>`` / ``>=``, which orders strings
# by Unicode code point ('a' > 'Z', 'z' > 'Ä'). A pocket predicate, however, is
# evaluated by the TARGET database under ITS collation (en_US/ICU order case-
# and accent-insensitively and differ from code-point order). When the code-
# point comparison disagrees with the database's collation, an ACCEPTED pocket
# can OMIT rows that belong to the query and serve an incomplete result as
# complete -- a silent wrong-numbers defect.
#
# Fail closed: ordering comparisons are only proven collation-equivalent to the
# target for NUMERIC operands (integers/floats sort identically everywhere) and
# for strings whose byte order is collation-invariant. The only string family
# we can prove invariant WITHOUT a live per-column collation lookup on the hot
# path is ISO-8601 date / datetime literals: they contain solely ASCII digits
# and the fixed separators ``- : T . + Z`` and a space, all of which sort
# identically under C, en_US and ICU collations, so their lexicographic order
# equals their chronological order on every target. This retains the dominant
# real string-range case (date pickers emit ISO dates) while refusing free-text
# ordering (mixed-case region names, product codes, etc.), which no longer
# narrows and falls back to source.
#
# A False return here NEVER accepts an under-covering pocket -- it only makes a
# pocket look non-narrowing, so the router falls back to source (safe). This is
# the single root-cause chokepoint for the whole ordering-narrowing surface.
import re as _re

# Strict ISO-8601 date / datetime shapes, WITHOUT numeric UTC offsets.
# Fable R1 A-1: a timezone offset like ``+05:30`` makes lexicographic order
# diverge from instant order (``T12:00+09:00`` < ``T05:00Z`` as instants but
# ``>`` as strings). Allowing offsets re-opens the Bug-7933 defect class.
# Trailing ``Z`` is safe ONLY when skeleton-matched (see
# ``_ordering_collation_safe`` below). Fractional seconds are permitted; they
# are digits/dots at a fixed position and do not affect collation-safety.
_ISO_DATE_RE = _re.compile(
    r"^\d{4}-\d{2}-\d{2}"
    r"(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?Z?)?$"
)


def _is_collation_stable_str(val: str) -> bool:
    """True when a string's lexicographic order equals its collation order on
    every supported target (i.e. an ISO-8601 date/datetime literal without a
    numeric timezone offset)."""
    return bool(_ISO_DATE_RE.match(val))


def _ordering_collation_safe(a: Any, b: Any) -> bool:
    """True when ``a`` and ``b`` may be ordered by Python comparison with the
    same result the target database would produce.

    Numeric-vs-numeric is always safe. String-vs-string is safe ONLY when both
    operands are ISO-8601 date/datetime shaped AND have the SAME digit-stripped
    skeleton (Fable R1 A-1: ``2024-01-01T12:00`` vs ``2024-01-01 04:00`` differ
    at position 10 — ``T`` (0x54) > `` `` (0x20) — but ``T04`` < ``T12``, so
    mixed separators can invert order). When skeletons match, every differing
    character is digit-vs-digit at the same temporal position, so lexicographic
    order equals chronological order under every collation. A numeric-vs-string
    pair is never ordering-comparable; returning False here makes that explicit.
    """
    a_num = isinstance(a, (int, float)) and not isinstance(a, bool)
    b_num = isinstance(b, (int, float)) and not isinstance(b, bool)
    if a_num and b_num:
        return True
    if isinstance(a, str) and isinstance(b, str):
        if not (_is_collation_stable_str(a) and _is_collation_stable_str(b)):
            return False
        # Fable R1 A-1: require identical digit-stripped skeletons. Different
        # skeletons (space-vs-T, presence/absence of seconds, Z-vs-no-Z,
        # differing fractional-second lengths) can make the first differing
        # character a non-digit separator whose ASCII code does not correspond
        # to temporal magnitude — defeating the collation-safe guarantee.
        return _re.sub(r"\d", "", a) == _re.sub(r"\d", "", b)
    # Mixed numeric/string or any other type combination: not provably safe.
    return False


def _gt(a: Any, b: Any) -> bool:
    # F-005-07 / Bug-7933: fail closed unless ordering is collation-equivalent
    # to the target (numeric or ISO-date/datetime string). Non-invariant string
    # ordering (case/accent-sensitive under code point) must NOT narrow.
    if not _ordering_collation_safe(a, b):
        return False
    try:
        return a > b
    except TypeError:
        return False


def _gte(a: Any, b: Any) -> bool:
    # F-005-07 / Bug-7933: see _gt. Numeric/date-typed ordering retained;
    # mixed-case free-text string ordering fails closed.
    if not _ordering_collation_safe(a, b):
        return False
    try:
        return a >= b
    except TypeError:
        return False


def predicate_set_contains(pocket_predicates: list[dict], query_predicates: list[dict]) -> bool:
    """True only when the existing implication rules prove query lies in pocket."""
    for predicate in pocket_predicates:
        name = str(predicate.get("column_name") or "").lower()
        if not name or not any(
            str(query.get("column_name") or "").lower() == name
            and _query_narrows_into_pocket(
                str(predicate.get("operator") or "").lower(), predicate.get("value"),
                str(query.get("operator") or "").lower(), query.get("value"),
                pocket_escape=predicate.get("like_escape"), query_escape=query.get("like_escape"),
            )
            for query in query_predicates
        ):
            return False
    return True
