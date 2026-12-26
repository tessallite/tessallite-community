"""Named list builder-definition to MDX compiler.

Converts structured builder_definition JSON into MDX set expressions.
Supports: fixedMembers, topN, filter builder types.
"""
from __future__ import annotations

import re


class CompilationError(ValueError):
    """Raised when a builder definition cannot be compiled to MDX."""


# The list kinds (``list_type``) the list editor writes a structured definition
# (``builder_definition``) for. The members of such a list are worked out from
# that definition; the expression alone is not enough. ``advanced_mdx`` is the
# one kind that is an expression only.
STRUCTURED_LIST_TYPES = ("fixed", "dynamic_top_n", "filtered", "sql_fixed")


def missing_definition_error(
    name: object, list_type: object, builder_definition: object,
) -> str | None:
    """The one save rule: a list of a structured kind carries its definition.

    Returns the message to refuse the save with, or ``None`` when the list may
    be saved. The kind is read from ``list_type`` only; neither the name nor
    the expression text is inspected. Every path that stores a named list
    calls this: create, update and list-version revert in the model service,
    and the snapshot import in ``shared.model_snapshot.rehydrator``.
    """
    if list_type not in STRUCTURED_LIST_TYPES:
        return None
    if isinstance(builder_definition, dict) and builder_definition:
        return None
    return (
        f"Named list {str(name or '<unnamed>')!r} is of kind {list_type!r} but "
        "has no structured definition (builder_definition). Save the list "
        "with its definition, or save it as kind 'advanced_mdx' if it is "
        "written as an expression only."
    )


def stored_without_definition_notice(
    name: object, list_type: object, builder_definition: object,
) -> str | None:
    """What to tell a user about a STORED list that lacks its definition.

    Such a list can only come from a version saved before the save rule
    (a list-version revert or a model version restore puts it back). The same
    rule decides; the text adds what the user sees and how to repair it.
    """
    missing = missing_definition_error(name, list_type, builder_definition)
    if missing is None:
        return None
    return (
        f"{missing} Until then the list returns no members in the preview "
        "and in the Excel add-in. To repair it, open the list in the list "
        "editor, complete its definition and save."
    )


# Control characters are never valid inside an MDX identifier or literal and
# would let a member key/value break the generated expression. Reject them.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _reject_control_chars(text: str, what: str) -> None:
    if _CONTROL_CHARS.search(text):
        raise CompilationError(f"{what} contains control characters")


def _escape_mdx_name(name: str) -> str:
    """Escape an MDX bracketed identifier — a literal ``]`` is doubled."""
    _reject_control_chars(name, "Identifier")
    return name.replace("]", "]]")


def _escape_member_key(key: str) -> str:
    """Escape an MDX member key used inside ``&[...]`` — ``]`` is doubled."""
    _reject_control_chars(key, "Member key")
    return key.replace("]", "]]")


def _quote_member(dim: str, hier: str, key: str) -> str:
    return (
        f"[{_escape_mdx_name(dim)}].[{_escape_mdx_name(hier)}]."
        f"&[{_escape_member_key(key)}]"
    )


def _all_members(entity: str) -> str:
    """The member set of a dimension, as ``[Dimension].[Hierarchy].Members``.

    The hierarchy of a dimension carries the dimension's name, the same default
    ``_compile_fixed_members`` applies. The XMLA gateway places the members on
    a PivotTable axis only when the hierarchy is named (Bug-11068).
    """
    name = _escape_mdx_name(entity)
    return f"[{name}].[{name}].Members"


def _check_reference(name: str, meta: dict, kind: str) -> None:
    """Bug-7250: reject a builder reference the model does not define.

    ``meta`` is the model metadata the caller loaded (``{"dimensions": [...],
    "measures": [...]}``, names as the builder UI offers them). Validation runs
    only when the caller supplied that list; the comparison is
    case-insensitive, like the named-set reference checks elsewhere.
    """
    known = meta.get(kind)
    if known is None:
        return
    if name.lower() not in {str(k).lower() for k in known}:
        label = "dimension" if kind == "dimensions" else "measure"
        raise CompilationError(f"Unknown {label} {name!r}: it is not in this model")


def topn_count(value: object) -> int:
    """Bug-7263: the single Top-N count rule — a whole number of at least 1.

    Booleans are rejected (``True`` is an ``int`` in Python) and a fractional
    value is rejected instead of being truncated, so ``0.5`` can never compile
    to ``TopCount(..., 0, ...)``. A whole-valued float such as ``3.0`` (what a
    JSON client may send) is accepted as ``3``.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CompilationError("topN 'count' must be a whole number of at least 1")
    if value != value or value in (float("inf"), float("-inf")) or value != int(value):
        raise CompilationError(
            f"topN 'count' must be a whole number of at least 1 (got {value})"
        )
    if value < 1:
        raise CompilationError("topN 'count' must be a whole number of at least 1")
    return int(value)


def _coerce_member_key(member: object, ordinal: int) -> str:
    if isinstance(member, dict):
        if "key" not in member or member.get("key") in (None, ""):
            raise CompilationError(
                f"fixedMembers member {ordinal} requires a non-empty 'key'"
            )
        key = member["key"]
    else:
        key = member

    if isinstance(key, bool) or not isinstance(key, (str, int, float)):
        raise CompilationError(
            f"fixedMembers member {ordinal} key must be a string or number"
        )
    text = str(key)
    if not text:
        raise CompilationError(
            f"fixedMembers member {ordinal} requires a non-empty key"
        )
    return text


def _compile_fixed_members(defn: dict, meta: dict) -> str:
    members = defn.get("members", [])
    if not members:
        raise CompilationError("fixedMembers requires at least one member")

    dim = defn.get("dimension", "")
    hier = defn.get("hierarchy", dim)
    if not dim:
        raise CompilationError("fixedMembers requires a 'dimension' field")
    _check_reference(dim, meta, "dimensions")

    member_refs = [
        _quote_member(dim, hier, _coerce_member_key(m, i + 1))
        for i, m in enumerate(members)
    ]
    return "{ " + ", ".join(member_refs) + " }"


def _compile_top_n(defn: dict, meta: dict) -> str:
    entity = defn.get("entity", "")
    count = defn.get("count")
    measure = defn.get("measure", "")
    direction = defn.get("direction", "top")

    if not entity:
        raise CompilationError("topN requires an 'entity' (dimension.hierarchy.level)")
    count = topn_count(count)
    if not measure:
        raise CompilationError("topN requires a 'measure'")
    _check_reference(entity, meta, "dimensions")
    _check_reference(measure, meta, "measures")

    direction = direction.lower()  # normalize so "Top"/"TOP" map to "top"
    _DIRECTION_MAP = {"top": "TopCount", "bottom": "BottomCount"}
    func_name = _DIRECTION_MAP.get(direction)
    if func_name is None:
        raise CompilationError(
            f"topN direction must be 'top' or 'bottom'; got {direction!r}"
        )
    return (
        f"{func_name}({_all_members(entity)}, {count}, "
        f"[Measures].[{_escape_mdx_name(measure)}])"
    )


def _compile_filter(defn: dict, meta: dict) -> str:
    entity = defn.get("entity", "")
    conditions = defn.get("conditions", [])
    logic = defn.get("logic", "AND").upper()

    if not entity:
        raise CompilationError("filter requires an 'entity' (dimension.hierarchy.level)")
    if not conditions:
        raise CompilationError("filter requires at least one condition")
    _check_reference(entity, meta, "dimensions")

    _OP_MAP = {
        "=": "=", "equals": "=",
        "!=": "<>", "not_equals": "<>",
        ">": ">", "greater_than": ">",
        "<": "<", "less_than": "<",
        ">=": ">=", "greater_or_equal": ">=",
        "<=": "<=", "less_or_equal": "<=",
    }

    mdx_conditions = []
    for cond in conditions:
        field = cond.get("field", "")
        op = cond.get("operator", "=")
        value = cond.get("value")
        if not field:
            raise CompilationError("Each condition requires a 'field'")
        _check_reference(field, meta, "measures")
        mdx_op = _OP_MAP.get(op)
        if mdx_op is None:
            raise CompilationError(f"Unsupported operator: {op}")
        if isinstance(value, str):
            # F-018-17: escape embedded double-quotes so a value cannot close the
            # MDX string literal and inject trailing expression text.
            _reject_control_chars(value, "Filter value")
            value_expr = '"' + value.replace('"', '""') + '"'
        elif value is None:
            raise CompilationError("Each condition requires a 'value'")
        else:
            value_expr = str(value)
        mdx_conditions.append(
            f"[Measures].[{_escape_mdx_name(field)}] {mdx_op} {value_expr}"
        )

    _LOGIC_MAP = {"AND": " AND ", "OR": " OR "}
    joiner = _LOGIC_MAP.get(logic)
    if joiner is None:
        raise CompilationError(
            f"filter logic must be 'AND' or 'OR'; got {logic!r}"
        )
    combined = joiner.join(mdx_conditions)
    return f"Filter({_all_members(entity)}, {combined})"


_COMPILERS = {
    "fixedMembers": _compile_fixed_members,
    "fixed": _compile_fixed_members,
    "topN": _compile_top_n,
    "dynamic_top_n": _compile_top_n,
    "filter": _compile_filter,
    "filtered": _compile_filter,
}


def compile_definition(builder_def: dict, model_metadata: dict | None = None) -> str:
    """Compile a builder_definition JSON into an MDX set expression.

    Args:
        builder_def: The builder definition dict with a ``type`` key.
        model_metadata: Optional model metadata. When it carries a
            ``dimensions`` / ``measures`` name list, every builder reference
            must name one of them (Bug-7250); without it only the shape of
            the definition is checked.

    Returns:
        MDX set expression string.

    Raises:
        CompilationError: If the definition is invalid or unsupported.
    """
    if not isinstance(builder_def, dict):
        raise CompilationError("builder_definition must be a dict")

    build_type = builder_def.get("type", "")
    compiler = _COMPILERS.get(build_type)
    if compiler is None:
        raise CompilationError(
            f"Unsupported builder type: {build_type!r}. "
            f"Supported: {', '.join(sorted(_COMPILERS.keys()))}"
        )
    return compiler(builder_def, model_metadata or {})


def validate_stored_expression(builder_def: dict, expression: object) -> None:
    """Require the stored MDX to agree with the builder, allowing outer whitespace."""
    if not isinstance(builder_def, dict):
        raise CompilationError("builder_definition must be a dict")
    compiled = "" if builder_def.get("type") == "sql_query" else compile_definition(builder_def)
    if not isinstance(expression, str) or expression.strip() != compiled:
        raise CompilationError("The MDX expression must match the builder definition.")


def explain_definition(builder_def: dict) -> str:
    """Return a plain-English explanation of a builder definition."""
    if not isinstance(builder_def, dict):
        return "Invalid definition"

    build_type = builder_def.get("type", "")

    if build_type in ("fixedMembers", "fixed"):
        members = builder_def.get("members", [])
        dim = builder_def.get("dimension", "unknown")
        count = len(members)
        return f"A fixed list of {count} member(s) from the {dim} dimension."

    if build_type in ("topN", "dynamic_top_n"):
        count = builder_def.get("count", "?")
        entity = builder_def.get("entity", "unknown")
        measure = builder_def.get("measure", "unknown")
        direction = builder_def.get("direction", "top")
        word = "highest" if direction == "top" else "lowest"
        return f"The {word} {count} items from {entity} ranked by {measure}."

    if build_type in ("filter", "filtered"):
        entity = builder_def.get("entity", "unknown")
        conditions = builder_def.get("conditions", [])
        logic = builder_def.get("logic", "AND")
        cond_count = len(conditions)
        return (
            f"Members from {entity} matching {cond_count} condition(s) "
            f"combined with {logic}."
        )

    if build_type == "sql_query":
        return "Members returned by the Named List's SQL query."

    return f"Advanced MDX expression (type: {build_type})."
