"""Identify saved-set references using the common MDX parser output."""
from __future__ import annotations

from .ts_mdx_parser import MdxReference

# Bug-6073: MDX reserved words and common set/member/statistical function names.
# The named-set inliner replaces a set reference with the set's stored MDX
# expression. The bracket-quoted form ``[Name]`` is an unambiguous identifier
# and is always safe to replace. The BARE (unquoted) form, however, matches any
# whole-word occurrence — so a set whose name collides with an MDX keyword or
# function (e.g. a set literally named ``Order`` or ``Filter``) would rewrite
# the ``Order(...)`` / ``Filter(...)`` function CALLS inside the very same
# query, corrupting the MDX into an invalid or wrong statement. When a set name
# collides with a token in this set we perform ONLY the bracketed replacement
# and skip the bare one: a legitimately keyword-named set must be referenced in
# brackets to be inlined, which is safe; skipping the ambiguous bare rewrite is
# strictly better than corrupting the statement. Compared case-insensitively.
_MDX_RESERVED_LOWER: frozenset[str] = frozenset(
    w.lower()
    for w in (
        # Statement / axis keywords
        "WITH", "SELECT", "FROM", "WHERE", "ON", "COLUMNS", "ROWS", "PAGES",
        "SECTIONS", "CHAPTERS", "AXIS", "NON", "EMPTY", "MEMBER", "SET", "AS",
        "DIMENSION", "PROPERTIES", "CELL", "CALCULATED", "CURRENTCUBE",
        # Bare syntactic FLAG tokens (Bug-6073, Codex R1). These appear as bare
        # words inside function calls — Order(set, expr, BDESC),
        # Descendants(m, lvl, SELF_AND_BEFORE), DrilldownLevel(set, , POST) — so
        # a set named after one of them would clobber the flag if inlined bare.
        "ASC", "DESC", "BASC", "BDESC",
        "SELF", "AFTER", "BEFORE", "BEFORE_AND_AFTER", "SELF_AND_AFTER",
        "SELF_AND_BEFORE", "SELF_BEFORE_AFTER", "LEAVES",
        "INCLUDEEMPTY", "EXCLUDEEMPTY", "RECURSIVE", "INCLUDE_CALC_MEMBERS",
        "PRE", "POST", "ALL", "CONSTRAINED",
        # Logical / conditional
        "CASE", "WHEN", "THEN", "ELSE", "END", "IIF", "IS", "NULL", "AND",
        "OR", "NOT", "XOR",
        # Set / member navigation functions
        "MEMBERS", "CHILDREN", "DESCENDANTS", "ANCESTOR", "ANCESTORS",
        "PARENT", "FIRSTCHILD", "LASTCHILD", "PREVMEMBER", "NEXTMEMBER",
        "LEAD", "LAG", "COUSIN", "SIBLINGS", "CURRENTMEMBER", "DEFAULTMEMBER",
        "ALLMEMBERS", "LEVEL", "LEVELS", "HIERARCHY", "ORDINAL",
        # Set operators / builders
        "FILTER", "ORDER", "TOPCOUNT", "BOTTOMCOUNT", "TOPSUM", "BOTTOMSUM",
        "TOPPERCENT", "BOTTOMPERCENT", "HEAD", "TAIL", "SUBSET", "UNION",
        "EXCEPT", "INTERSECT", "CROSSJOIN", "HIERARCHIZE", "DISTINCT",
        "GENERATE", "EXTRACT", "EXISTS", "NONEMPTY", "DRILLDOWNLEVEL",
        "DRILLDOWNMEMBER", "DRILLUPLEVEL", "DRILLUPMEMBER", "TOGGLEDRILLSTATE",
        # Aggregation / statistical
        "SUM", "COUNT", "AVG", "MIN", "MAX", "AGGREGATE", "MEDIAN", "STDEV",
        "STDDEV", "VAR", "VARIANCE", "RANK", "COALESCEEMPTY",
        # Time-series
        "PARALLELPERIOD", "PERIODSTODATE", "YTD", "QTD", "MTD", "WTD",
        "CLOSINGPERIOD", "OPENINGPERIOD", "LASTPERIODS", "CLOSINGPERIOD",
        # String / value / conversion
        "STRTOSET", "STRTOMEMBER", "STRTOVALUE", "SETTOARRAY", "ITEM",
        "NAME", "UNIQUENAME", "VALUE", "MEMBERVALUE", "FORMAT", "TUPLE",
        "PROPERTIES",
    )
)



def named_set_reference_name(reference: MdxReference) -> str | None:
    """Use the same lowercase identity as the stored named-set namespace."""
    if reference.declared:
        return None
    node = reference.node
    if node.kind == "ref" and len(node.segments) == 1 and node.segments[0].kind == "name":
        return node.segments[0].text.lower()
    if node.kind == "name" and not reference.applied:
        name = node.text.lower()
        if name not in _MDX_RESERVED_LOWER:
            return name
    return None
