"""Model-first dimension substitution.

A non-temporal expression dimension that duplicates a model dimension
is replaced by that dimension before validation. The model's
own dimension is the modeller's definition, with its description and its
security; a function that recomputes it is a second copy of that definition.

Identity is decided by the ONE shared canonicaliser
(``shared.semantic.derived_expression``), the same code the query-router uses
for expression-key routing, so "same dimension" here is byte-identical to
"same key" there. No name
heuristic and no private normaliser (derived-grain routing spec §11.1).

Inputs come from the model profile assembled in ``prompt/assembler.py``:

- ``dimension_fingerprints``: ``{fingerprint: dimension name}`` for every
  in-scope derived (UDA / calculated) dimension;
- ``physical_columns``: ``{dimension name: physical column name}`` for every
  in-scope physical dimension, used to render planner expressions in the
  physical form the stored definitions use.

Both are persona-narrowed, so an out-of-scope dimension can never be
substituted in. Everything fails closed: no definition, no physical mapping,
a definition that does not parse, or a duplicate fingerprint means the plan
runs as written.
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

from shared.semantic.derived_expression import canonicalise_sql
from src.planning.plan_edits import (
    rename_sort_dimension,
    replace_dimension_ref,
    replace_dimension_ref_with_many,
)
from src.tools.expressions import (
    Arith,
    BoolOp,
    Case,
    Comparison,
    DimRef,
    ExprNode,
    FieldRef,
    FuncCall,
    Literal,
    NotPred,
    PredRef,
    normalize_dimension,
    normalize_dimensions,
    render,
)
from src.tools.spec import QueryToolCall


def expression_fingerprint(sql: str) -> str | None:
    """Fingerprint of a stored definition or a rendered planner expression.

    ``None`` when the text does not parse to one expression. Unknown
    functions are NOT a rejection: the registry marks them distinctly, and
    two identical texts still share one fingerprint (EXTRACT is such a case).
    """
    if not isinstance(sql, str) or not sql.strip():
        return None
    canonical = canonicalise_sql(sql, input_dialect="postgres")
    return canonical.fingerprint if canonical is not None else None


def build_fingerprint_index(definitions: dict[str, str]) -> dict[str, str]:
    """``{dimension name: definition SQL}`` -> ``{fingerprint: dimension name}``.

    A fingerprint shared by two dimensions is ambiguous and dropped, so the
    substitution never has to guess.
    """
    index: dict[str, str] = {}
    ambiguous: set[str] = set()
    for name, definition in definitions.items():
        fingerprint = expression_fingerprint(definition)
        if fingerprint is None:
            continue
        if fingerprint in index and index[fingerprint] != name:
            ambiguous.add(fingerprint)
            continue
        index[fingerprint] = name
    for fingerprint in ambiguous:
        index.pop(fingerprint, None)
    return index


def _to_physical(node: ExprNode, physical_columns: dict[str, str]) -> ExprNode | None:
    """Rewrite semantic field references to physical column names.

    ``None`` when any field has no physical mapping (a derived dimension used
    inside an expression, or a name outside the persona scope).
    """
    if isinstance(node, FieldRef):
        column = physical_columns.get(node.name)
        return FieldRef(column) if column else None
    if isinstance(node, Literal):
        return node
    if isinstance(node, FuncCall):
        if node.over is not None:
            return None  # a window never duplicates a model dimension
        args: list[ExprNode] = []
        for arg in node.args:
            rewritten = _to_physical(arg, physical_columns)
            if rewritten is None:
                return None
            args.append(rewritten)
        return FuncCall(node.fn, tuple(args))
    if isinstance(node, Arith):
        left = _to_physical(node.left, physical_columns)
        right = _to_physical(node.right, physical_columns)
        if left is None or right is None:
            return None
        return Arith(node.op, left, right)
    if isinstance(node, Case):
        # CASE groupings carry predicates; not substituted (fail closed).
        return None
    return None


def physical_fingerprint(node: ExprNode, physical_columns: dict[str, str]) -> str | None:
    physical = _to_physical(node, physical_columns)
    if physical is None:
        return None
    try:
        return expression_fingerprint(render(physical))
    except Exception:
        return None


def profile_for_model(bundle: Any | None, model_id: Any) -> Any | None:
    """The bundle's profile for ``model_id``, compared as a UUID.

    Validation and execution accept any valid UUID spelling (Bug-10739), so
    every plan step must find the same profile for it.
    """
    if bundle is None:
        return None

    def _key(value: Any) -> Any:
        try:
            return UUID(str(value))
        except (TypeError, ValueError):
            return str(value)

    wanted = _key(model_id)
    for profile in getattr(bundle, "model_profiles", []) or []:
        if _key(getattr(profile, "id", "")) == wanted:
            return profile
    return None


def _profile_for_call(call: QueryToolCall, bundle: Any | None) -> Any | None:
    return profile_for_model(bundle, call.model_id)


_TEMPORAL_FNS = frozenset({"date_trunc", "extract", "date_part", "datepart"})


def _is_temporal_call(node: Any) -> bool:
    """True when the expression contains a date truncation or extraction.

    Period planning does not treat these as proof of a model attribute.
    A calculated field is an ordinary attribute; its definition is not read
    to decide which period it is (period windows, D3). A wrapped operation,
    such as ``COALESCE(EXTRACT(MONTH FROM d), 0)``, is still a period
    expression.
    """
    if isinstance(node, FuncCall):
        return str(node.fn).lower() in _TEMPORAL_FNS or any(
            _is_temporal_call(arg) for arg in node.args
        )
    if isinstance(node, Arith):
        return _is_temporal_call(node.left) or _is_temporal_call(node.right)
    if isinstance(node, Case):
        return any(
            _is_temporal_call(arm.when) or _is_temporal_call(arm.then) for arm in node.arms
        ) or _is_temporal_call(node.else_)
    if isinstance(node, Comparison):
        right = node.right if isinstance(node.right, (tuple, list)) else (node.right,)
        return _is_temporal_call(node.left) or any(_is_temporal_call(r) for r in right)
    if isinstance(node, (BoolOp, NotPred)):
        args = node.args if isinstance(node, BoolOp) else (node.arg,)
        return any(_is_temporal_call(arg) for arg in args)
    return False


def _grain_shorthand(ref: DimRef) -> tuple[str, str] | None:
    """``(unit, semantic date field)`` for a grain shorthand ref, else None."""
    raw = ref.raw
    if not isinstance(raw, dict) or "grain" not in raw or "expr" in raw:
        return None
    node = ref.node
    if (
        isinstance(node, FuncCall)
        and node.fn == "date_trunc"
        and len(node.args) == 2
        and isinstance(node.args[0], Literal)
        and isinstance(node.args[1], FieldRef)
    ):
        return str(node.args[0].value).lower(), node.args[1].name
    return None


def _literal_value(node: Any) -> tuple[bool, Any]:
    """``(ok, value)`` for a literal right-hand side of a comparison."""
    if node is None:
        return True, None
    if isinstance(node, Literal):
        return True, node.value
    if isinstance(node, (tuple, list)):
        values = []
        for item in node:
            if not isinstance(item, Literal):
                return False, None
            values.append(item.value)
        return True, values
    return False, None


def _flat_filter_for(
    ref: PredRef,
    fingerprints: dict[str, str],
    physical_columns: dict[str, str],
    in_scope: set[str],
) -> dict[str, Any] | None:
    """The plain ``{name, op, value}`` filter equivalent to a structured
    comparison whose left side duplicates an in-scope model dimension.

    Only a top-level comparison with a literal right side qualifies; boolean
    compositions, column-to-column comparisons and anything without a twin
    stay structured (fail closed). The router then sees a dimension filter,
    which counts toward the aggregate grain.
    """
    node = ref.node
    if not isinstance(node, Comparison) or isinstance(node.left, FieldRef):
        return None
    if _is_temporal_call(node.left):
        return None
    fingerprint = physical_fingerprint(node.left, physical_columns)
    twin = fingerprints.get(fingerprint) if fingerprint else None
    if not twin or twin not in in_scope:
        return None
    ok, value = _literal_value(node.right)
    if not ok:
        return None
    op = node.op
    if op == "between" and not (isinstance(value, list) and len(value) == 2):
        return None
    if op == "in" and not (isinstance(value, list) and value):
        return None
    if op in ("is_null", "is_not_null"):
        return {"name": twin, "op": op, "value": None}
    return {"name": twin, "op": op, "value": value}


def prefer_model_filters(call: QueryToolCall, bundle: Any | None) -> bool:
    """Rewrite structured WHERE comparisons on a derived expression as plain
    filters on the in-scope model dimension with the identical definition.

    Same identity as :func:`prefer_model_dimensions`, so a substituted
    grouping and a substituted filter land on the same attribute. Returns
    True when the plan changed.
    """
    profile = _profile_for_call(call, bundle)
    fingerprints: dict[str, str] = dict(getattr(profile, "dimension_fingerprints", None) or {})
    physical_columns: dict[str, str] = dict(getattr(profile, "physical_columns", None) or {})
    in_scope = set(getattr(profile, "dimension_names", []) or [])
    refs = list(getattr(call, "where_refs", None) or [])
    if not refs or not fingerprints or not physical_columns or not in_scope:
        return False
    kept: list[PredRef] = []
    changed = False
    for ref in refs:
        flat = _flat_filter_for(ref, fingerprints, physical_columns, in_scope)
        if flat is None:
            kept.append(ref)
            continue
        call.where.append(flat)
        changed = True
    if changed:
        call.where_refs = kept
    return changed


def prefer_model_dimensions(call: QueryToolCall, bundle: Any | None) -> bool:
    """Replace expression dimensions by the model dimensions they duplicate.

    Match non-temporal expressions to in-scope dimensions by physical
    fingerprint. Leave grain shorthand and temporal calls to the planner
    so the declared hierarchy determines the period. Return True on change.
    """
    profile = _profile_for_call(call, bundle)
    fingerprints: dict[str, str] = dict(getattr(profile, "dimension_fingerprints", None) or {})
    physical_columns: dict[str, str] = dict(getattr(profile, "physical_columns", None) or {})
    in_scope = set(getattr(profile, "dimension_names", []) or [])
    if not fingerprints or not physical_columns or not in_scope:
        return False

    refs = call.dimension_refs or normalize_dimensions(call.dimensions)
    call.dimension_refs = refs
    changed = False
    for ref in list(refs):
        if ref.is_bare:
            continue
        shorthand = _grain_shorthand(ref)
        if shorthand is not None or _is_temporal_call(ref.node):
            # Declared hierarchy attributes are how a period is chosen.
            # Rewriting a truncation into EXTRACT(YEAR) plus a cyclic part
            # reads the calculated-field definition and can pair a Gregorian
            # year with an ISO week. Leave the expression for the planner.
            continue
        fingerprint = physical_fingerprint(ref.node, physical_columns)
        twin = fingerprints.get(fingerprint) if fingerprint else None
        if not twin or twin not in in_scope:
            continue
        _substitute_one(call, ref, twin)
        changed = True
    return changed


def time_hierarchies_for_dimension(profile: Any | None, dimension: str) -> list[dict]:
    return [
        entry for entry in getattr(profile, "hierarchies", None) or []
        if entry.get("kind") == "time" and (
            entry.get("date_dimension") == dimension
            or any(level.get("dimension") == dimension for level in entry.get("levels") or [])
        )
    ]


def _time_hierarchy_levels(profile: Any | None, dimension: str) -> list[str] | None:
    """Levels of the one time hierarchy that contains ``dimension``.

    A hierarchy contains the date it is declared on as well as its levels.
    None when there is not exactly one such hierarchy. The level list is
    the declared membership. A calculated-field formula is not read.
    """
    matches = [
        [
            level.get("dimension")
            for level in entry.get("levels") or []
            if level.get("dimension")
        ]
        for entry in time_hierarchies_for_dimension(profile, dimension)
    ]
    if len(matches) != 1:
        return None
    return matches[0]


def year_dimension_for_part(part_dimension: str, profile: Any | None) -> str | None:
    """The year level of the same declared time hierarchy as ``part_dimension``.

    None when the part is not on exactly one time hierarchy, or that
    hierarchy does not have exactly one year level. The formula of a
    calculated field is not read.
    """
    levels = _time_hierarchy_levels(profile, part_dimension)
    if not levels:
        return None
    in_scope = set(getattr(profile, "dimension_names", []) or [])
    part_unit = None
    years: list[str] = []
    for entry in getattr(profile, "hierarchies", None) or []:
        if entry.get("kind") != "time":
            continue
        entry_levels = entry.get("levels") or []
        names = [level.get("dimension") for level in entry_levels]
        if part_dimension not in names:
            continue
        for level in entry_levels:
            if level.get("dimension") == part_dimension:
                part_unit = level.get("time_unit")
            if level.get("time_unit") == "year" and level.get("dimension"):
                years.append(level["dimension"])
        break
    if part_unit == "year":
        return None
    years = [name for name in years if name != part_dimension and (not in_scope or name in in_scope)]
    if len(years) != 1:
        return None
    return years[0]


def _substitute_one(call: QueryToolCall, ref: DimRef, dimension: str) -> None:
    if dimension in call.dimensions and dimension != ref.alias:
        # Already selected: drop the duplicate expression instead of doubling it.
        replace_dimension_ref_with_many(call, ref.alias, [])
        rename_sort_dimension(call, ref.alias, dimension)
        return
    taken = {item.alias for item in (call.dimension_refs or []) if item.alias != ref.alias}
    replace_dimension_ref(call, ref.alias, normalize_dimension(dimension, taken))
    rename_sort_dimension(call, ref.alias, dimension)
