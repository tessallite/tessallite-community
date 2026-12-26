"""Narration: take rows + the original question, produce the user-facing answer.

This is the second LLM call per turn. The system prompt carries the project
context, brand guidelines, content rules, and safety policy. The user prompt
frames the task conversationally: what the user asked, the answer data, any
prior question history, and a concrete output format example for this turn.
"""
from __future__ import annotations

import contextlib
import json
import logging
from typing import TYPE_CHECKING, Any

from shared.config.bootstrap import system_snapshot_get
from shared.config.registry import default_for_key
from shared.result_members import member_label_overrides
from shared.llm.adapter import LLMAdapter
from src.exec.query import QueryExecution
from src.prompt.data import data_block
from src.narrate.formatting import (
    extract_date_ranges,
    prepare_narration_evidence,
)

from src.prompt.content import prompt_text

if TYPE_CHECKING:
    from src.sse.events import EventPublisher

logger = logging.getLogger(__name__)

_PROMPT = json.loads(prompt_text("narrate.json"))

DEFAULT_NARRATE_ROWS = default_for_key("agent.narrate_rows")

_GUARD_NO_DERIVE = _PROMPT["guard_no_derive"]

_GUARD_DATE_RANGE = _PROMPT["guard_date_range"]

# Bug-5351 — when the result hit the query's row cap, the data shown is only the
# first part of the full set. The narrator must say so instead of implying the
# answer is complete.
_GUARD_TRUNCATED = _PROMPT["guard_truncated"]

_GUARD_RANKING_TIE_CAP = _PROMPT["guard_ranking_tie_cap"]

# R10 — when only the narration sample is capped (the backend result IS
# complete, but the narrator sees fewer rows; what the user sees of it depends
# on table/chart configuration, so no delivery promise is made — Bug-8508), the narrator must not claim the query was truncated or that data is
# missing. Instead it must acknowledge it is summarising from a sample and
# never present any aggregate, extreme, or total derived from that sample as
# exact/complete.
# NOTE: distinct wording from _GUARD_TRUNCATED on purpose — saying the data was
# "limited by a row cap" here would be false, since every row IS in the result.
# NOTE: says "returned to the user", not "in the data table" — the rendered
# table/chart is configuration-dependent (include_data_table, chart_max_rows),
# so a table promise could itself be a false disclosure.
_GUARD_NARRATOR_SAMPLED = _PROMPT["guard_narrator_sampled"]

# The execution cap and narration sample can both omit rows. A disclosure
# about the execution cap alone would leave the narrator free to call the
# sample maximum the peak of the larger table delivered to the user.
_GUARD_TRUNCATED_SAMPLED = _PROMPT["guard_truncated_sampled"]

_CONTROL_RECORD_INSTRUCTIONS = _PROMPT["control_record_instructions"]

_DUMP_INSTRUCTIONS = _PROMPT["dump_instructions"]


_TREND_SUMMARIZATION_INSTRUCTION = _PROMPT["trend_summarization_instruction"]

# R10 — sampled variant of the trend rules, used whenever the narrator sees
# fewer rows than were materialized (both the complete-result and the
# DB-truncated case). Commanding "state the absolute lowest and highest
# values" (rule 3 above) would order the narrator to present a sample-derived
# extreme as the true extreme — the exact silent-wrong-number path the R10
# guards forbid. This variant scopes extremes and trajectory to the shown
# rows. Wording notes: it says "returned rows/result", never "complete
# result" (false in the truncated case); it makes no claim about WHICH part
# of the period the shown rows are (the first rows in RESULT ORDER are the
# period's end for newest-first sorts, and nothing in particular for
# unordered output); and it does not promise a rendered table or complete
# series (both are configuration-dependent).
_TREND_SUMMARIZATION_INSTRUCTION_SAMPLED = _PROMPT["trend_summarization_instruction_sampled"]

_SHAPE_FACT_RULES = _PROMPT["shape_fact_rules"]

# Bug-11396: computed columns carry no meaning in their alias alone. The
# planner's own definition is shown so a window value is narrated as what it
# is, e.g. a running total up to that row rather than the row's own amount.
# Bug-11464: a running value is described by its window order and partition;
# the row shown last is not assumed to hold the total of all rows shown.
# Bug-11465: a ratio is stated as returned; the narrator never rescales it.
_COMPUTED_COLUMN_RULES = _PROMPT["computed_column_rules"]

_CUMULATIVE_FNS = frozenset({"running_sum"})
# Function recognition stays in the classifier even if content is edited.
_WINDOW_MEANINGS = {
    name: _PROMPT["window_meanings"][name]
    for name in ("moving_avg", "lag", "overall_avg", "rank", "dense_rank", "row_number", "ntile")
}


# Functions that return their argument's value unchanged in kind, so a share
# or ratio keeps its unit through them (Bug-11555/11556). A running total keeps
# its meaning only through round: ABS and a COALESCE fallback change the
# accumulated values (Bug-11725).
_VALUE_KEEPING_FNS = frozenset({"round", "abs", "coalesce"})


def _reached(node: Any, match) -> list[dict]:
    """Nodes for which ``match`` holds, reached from the root through arithmetic
    and value-keeping functions only. Below any other function (an aggregate,
    a window) the value is a different quantity (Bug-11466)."""
    if not isinstance(node, dict):
        return []
    if match(node):
        return [node]
    if "arith" in node:
        return _reached(node.get("left"), match) + _reached(node.get("right"), match)
    if node.get("fn") in _VALUE_KEEPING_FNS:
        return [n for arg in node.get("args") or [] for n in _reached(arg, match)]
    if "case" in node:
        # Bug-11726: a value chosen by CASE is one of its result branches.
        return [n for b in _case_branches(node) for n in _reached(b, match)]
    return []


def _case_branches(node: dict) -> list[Any]:
    """Result branches of a CASE node; a missing ELSE is ELSE NULL."""
    arms = [a.get("then") for a in node.get("case") or [] if isinstance(a, dict)]
    return arms + [node.get("else")]


def _node_text(node: Any) -> str:
    """Short readable form of a raw expression node, for window descriptions."""
    if isinstance(node, dict):
        if "field" in node:
            return str(node["field"])
        if "literal" in node:
            return str(node["literal"])
        if isinstance(node.get("fn"), str):
            return f"{node['fn']}(" + ", ".join(
                _node_text(a) for a in node.get("args") or []) + ")"
    return json.dumps(node, default=str, sort_keys=True)


def _is_hundred(node: Any) -> bool:
    return isinstance(node, dict) and node.get("literal") in (100, 100.0, "100")


def _is_literal(node: Any) -> bool:
    return isinstance(node, dict) and set(node) <= {"literal", "type"} and "literal" in node


def _over_of(node: Any) -> dict | None:
    return node.get("over") if isinstance(node, dict) and isinstance(node.get("over"), dict) else None


def _unwrap_zero_nullif(node: Any) -> Any:
    """Unwrap only a zero-safe NULLIF wrapper around a proven denominator."""
    while (isinstance(node, dict) and node.get("fn") == "nullif"
           and len(node.get("args") or []) == 2
           and _is_literal(node["args"][1])
           and node["args"][1].get("literal") in (0, 0.0, "0")):
        node = node["args"][0]
    return node


def _share_scope(div: dict) -> str | None:
    """Bug-11465/11643: a value over the window total of itself is a share of
    the overall total when the window is ``OVER ()``, of its group total when
    the window is only partitioned, and not a share when the window is ordered
    (a total to date)."""
    right = _unwrap_zero_nullif(div.get("right"))
    over = _over_of(right)
    if over is None or right.get("fn") != "sum" or right.get("args") != [div.get("left")]:
        return None
    if over.get("order_by"):
        return None
    return "group_share" if over.get("partition_by") else "share"


def _is_unitless(node: Any) -> bool:
    """Literal NULL or zero: compatible with any unit in a CASE or COALESCE."""
    return _is_literal(node) and node.get("literal") in (None, 0, 0.0, "0")


def _branches_scale(branches: list[Any]) -> str | None:
    """Bug-11644: the unit of a value chosen from several branches. Every
    branch must have the same unit; a share mixed with a plain number is
    ``unknown``."""
    # A missing ELSE is ELSE NULL.
    found = {_scale(b) for b in branches if b is not None and not _is_unitless(b)}
    if not found:
        return None
    return found.pop() if len(found) == 1 else "unknown"


def _quantity_of(node: Any) -> Any:
    """Evidence of the same quantity, from expression references only.

    Conditional sums of one field keep its units across periods. Distinct
    fields have unknown compatibility, even if their names suggest growth.
    This describes units only; it neither evaluates values nor infers intent.
    """
    if not isinstance(node, dict):
        return None
    if set(node) == {"field"}:
        return ("field", node["field"])
    if "case" in node or node.get("fn") == "coalesce":
        branches = _case_branches(node) if "case" in node else node.get("args") or []
        quantities = [_quantity_of(b) for b in branches
                      if b is not None and not _is_unitless(b)]
        return quantities[0] if quantities and all(q == quantities[0] for q in quantities) else None
    if node.get("fn") in {"sum", "avg", "min", "max", "running_sum", "moving_avg", "lag", "overall_avg", "round", "abs", "nullif"}:
        args = node.get("args") or []
        return _quantity_of(args[0]) if args else None
    left, right = node.get("left"), node.get("right")
    if node.get("arith") in {"mul", "div"} and _is_literal(right):
        return _quantity_of(left)
    if node.get("arith") == "mul" and _is_literal(left):
        return _quantity_of(right)
    if node.get("arith") in {"add", "sub"}:
        left_quantity, right_quantity = _quantity_of(left), _quantity_of(right)
        if left_quantity == right_quantity:
            return left_quantity
    return None


def _percent_scale(scale: str | None) -> str:
    if scale == "group_share":
        return "group_percent"
    return "percent" if scale in {"share", "relative_ratio"} else "unknown"


def _scale(node: Any) -> str | None:
    """Bug-11555: the unit of a value from its root operation and operands:
    None (a plain value), "share", "group_share", "ratio", "relative_ratio", "percent",
    "group_percent" or "unknown" when a share or ratio is transformed in a way whose unit cannot
    be named."""
    if not isinstance(node, dict):
        return None
    if node.get("fn") == "ratio_to_total":
        return "group_share" if _over_of(node) else "share"
    if "case" in node:
        return _branches_scale(_case_branches(node))
    if isinstance(node.get("fn"), str):
        args = node.get("args") or []
        if node["fn"] == "coalesce":
            return _branches_scale(args)
        if node["fn"] == "nullif":
            return _scale(args[0]) if len(args) == 2 else "unknown"
        if node["fn"] in _VALUE_KEEPING_FNS:
            # round(value, digits), abs(value): only the value carries a unit.
            return _scale(args[0]) if args else None
        if node["fn"] in {"avg", "min", "max"} and args:
            # Averaging/selecting percentages keeps their scale. It does not
            # prove that the result is a share of any one original group.
            if _scale(args[0]) in {"percent", "group_percent"}:
                return "percent"
        return "unknown" if any(_scale(arg) for arg in args) else None
    op = node.get("arith")
    if op is None:
        return None
    left, right = node.get("left"), node.get("right")
    if op == "div":
        # A / (B / k) is the same percentage scale as 100*A/B only when
        # k is exactly 100 and both declared quantities are compatible.
        # Unlike-unit rates remain conservative.
        if (isinstance(right, dict) and right.get("arith") == "div"
                and _is_hundred(right.get("right"))):
            numerator_quantity = _quantity_of(left)
            denominator_quantity = _quantity_of(right.get("left"))
            if numerator_quantity is not None and numerator_quantity == denominator_quantity:
                return "percent"
        # Normalize the two spellings of 100 * A / B through this same
        # derivation. Multiplication by 100 proves scale, never business units.
        if isinstance(left, dict) and left.get("arith") == "mul":
            a, b = left.get("left"), left.get("right")
            if _is_hundred(a) or _is_hundred(b):
                numerator = b if _is_hundred(a) else a
                return _percent_scale(_scale({"arith": "div", "left": numerator, "right": right}))
        scope = _share_scope(node)
        if scope:
            return scope
    left_scale, right_scale = _scale(left), _scale(right)
    if op in {"add", "sub"} and left_scale == "relative_ratio" and _is_literal(right):
        value = right.get("literal")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            # E.g. current/prior - 1 is still dimensionless; multiplying it
            # by 100 expresses the returned growth in percent.
            return "relative_ratio"
    if op == "mul" and (_is_hundred(left) or _is_hundred(right)):
        other = right_scale if _is_hundred(left) else left_scale
        if other is not None:
            return _percent_scale(other)
    if left_scale is not None or right_scale is not None:
        return "unknown"
    if op != "div" or _is_literal(right):
        return None
    quantity = _quantity_of(left)
    return "relative_ratio" if quantity is not None and quantity == _quantity_of(right) else "ratio"


_SCALE_MEANINGS = _PROMPT["scale_meanings"]


def _window_text(over: dict) -> str:
    order = ", ".join(
        f"{_node_text(o.get('expr'))} {str(o.get('direction') or 'asc').lower()}"
        for o in over.get("order_by") or [] if isinstance(o, dict))
    partition = ", ".join(_node_text(p) for p in over.get("partition_by") or [])
    text = f" ({order})" if order else ""
    return text + (_PROMPT["window_partition"].format(partition=partition) if partition else "")


def _cumulative_meaning(node: dict, *, derived: bool, roundings: int = 0) -> str:
    window = _window_text(_over_of(node) or {})
    if roundings:
        qualifier = _PROMPT["successively_rounded" if roundings > 1 else "rounded"]
        return _PROMPT["precision"].format(qualifier=qualifier, window=window)
    return _PROMPT["transformed" if derived else "cumulative"].format(window=window)


def _from_running_meaning(node: dict) -> str:
    return _PROMPT["running_value"].format(window=_window_text(_over_of(node) or {}))


_WINDOW_CONSTANT_FNS = frozenset({"sum", "avg", "min", "max", "count", "stddev", "variance"})


def _constant_in_window(node: Any, partition: list) -> bool:
    """A literal, or a window aggregate without an order whose partition is
    the running window's partition or coarser: one value across each running
    window, so scaling by it keeps a running total cumulative."""
    if _is_literal(node):
        value = node.get("literal")
        return value is not None and value != 0
    over = _over_of(node)
    return (over is not None and node.get("fn") in _WINDOW_CONSTANT_FNS
            and not over.get("order_by")
            and all(p in partition for p in over.get("partition_by") or []))


def _valid_round_wrapper(node: Any) -> bool:
    if not isinstance(node, dict) or node.get("fn") != "round":
        return False
    args = node.get("args")
    return (isinstance(args, list) and len(args) in (1, 2)
            and all(_is_literal(p) and isinstance(p.get("literal"), int)
                    and not isinstance(p.get("literal"), bool) for p in args[1:]))


def _rounding_depth_to_root(node: Any, root: dict) -> int:
    depth = 0
    while _valid_round_wrapper(node):
        depth += 1
        node = node["args"][0]
    return depth if node is root else 0


def _cumulative_root(node: Any) -> dict | None:
    """Bug-11642: the running total whose meaning ``node`` keeps. It is kept
    through rounding and through multiplication or division by a value
    constant across the running window; any other arithmetic (a ratio to a
    row's own value, a difference) is a new quantity. Bug-11725: ABS and a
    COALESCE fallback change values, so they do not keep it."""
    if not isinstance(node, dict):
        return None
    if node.get("fn") in _CUMULATIVE_FNS:
        return node
    if _valid_round_wrapper(node):
        return _cumulative_root(node["args"][0])
    op = node.get("arith")
    if op not in ("mul", "div"):
        return None
    left, right = node.get("left"), node.get("right")
    sides = [(left, right)] + ([(right, left)] if op == "mul" else [])
    for value, factor in sides:
        root = _cumulative_root(value)
        if root is not None and _constant_in_window(
                factor, (_over_of(root) or {}).get("partition_by") or []):
            return root
    return None


def _without_round(node: Any) -> Any:
    while isinstance(node, dict) and node.get("fn") == "round" and node.get("args"):
        node = node["args"][0]
    return node


def _transformed_running_meaning(node: Any) -> str | None:
    """Bug-11725/11726: ABS, a COALESCE fallback over a running total, or a
    CASE with a running total, share, ratio or rank in a branch, each named
    for what it returns."""
    node = _without_round(node)
    if not isinstance(node, dict):
        return None
    args = node.get("args") or []
    if node.get("fn") == "abs" and args and _cumulative_root(args[0]) is not None:
        return _PROMPT["negative"].format(
            window=_window_text(_over_of(_cumulative_root(args[0])) or {}),
        )
    if node.get("fn") == "coalesce" and args and _cumulative_root(args[0]) is not None:
        fallbacks = ", ".join(_node_text(a) for a in args[1:])
        return _PROMPT["fallback"].format(
            window=_window_text(_over_of(_cumulative_root(args[0])) or {}), fallbacks=fallbacks,
        )
    if "case" in node:
        meanings = [_column_meaning(b) for b in _case_branches(node) if b is not None]
        meanings = [m for m in meanings if m]
        if meanings:
            return (_PROMPT["conditional"] + "; or ".join(dict.fromkeys(meanings))
                    + _PROMPT["branches"])
    return None


def _window_root(node: Any) -> dict | None:
    """A window value itself, optionally rounded at non-negative precision.

    Arithmetic, ABS and fallbacks can change its quantity. Rounding an integer
    rank to tens can change its position, so it is not meaning-preserving.
    """
    if not isinstance(node, dict):
        return None
    if node.get("fn") in _WINDOW_MEANINGS:
        return node
    args = node.get("args") or []
    if node.get("fn") == "round" and args:
        precision = args[1:]
        if all(_is_literal(p) and isinstance(p.get("literal"), (int, float))
               and not isinstance(p.get("literal"), bool) and p["literal"] >= 0
               for p in precision):
            return _window_root(args[0])
    return None


def _window_meaning(node: Any) -> str | None:
    root = _cumulative_root(node)
    if root is not None:
        roundings = _rounding_depth_to_root(node, root)
        return _cumulative_meaning(root, derived=root is not node and not roundings,
                                   roundings=roundings)
    transformed = _transformed_running_meaning(node)
    if transformed:
        return transformed
    running = _reached(node, lambda n: n.get("fn") in _CUMULATIVE_FNS)
    if running:
        return _from_running_meaning(running[0])
    root = _window_root(node)
    if root is not None:
        return _WINDOW_MEANINGS[root["fn"]] + _window_text(_over_of(root) or {})
    for found in _reached(node, lambda n: n.get("fn") in _WINDOW_MEANINGS):
        return _PROMPT["derived_window"].format(
            meaning=_WINDOW_MEANINGS[found["fn"]], window=_window_text(_over_of(found) or {}),
        )
    return None


def _abs_share_scope(node: Any) -> str | None:
    """Prove every possible returned value is a share magnitude.

    Arbitrary descendant search is unsound: COALESCE(share, ABS(share)) can
    return the signed share. Follow only value-preserving wrappers and x100.
    """
    if not isinstance(node, dict):
        return None
    fn = node.get("fn")
    args = node.get("args") or []
    if fn == "abs" and args:
        child = args[0]
        scale = _scale(child)
        if scale in {"share", "group_share"}:
            return scale
        if scale in {"percent", "group_percent"}:
            return _share_percent_scope(child)
        return None
    if fn in {"round", "nullif"} and args:
        return _abs_share_scope(args[0])
    if fn == "coalesce":
        branches = args
    elif "case" in node:
        branches = _case_branches(node)
    else:
        branches = []
    if branches:
        scopes = []
        for branch in branches:
            if branch is None or _is_unitless(branch):
                continue
            scope = _abs_share_scope(branch)
            if scope is None:
                return None
            scopes.append(scope)
        return scopes[0] if scopes and all(scope == scopes[0] for scope in scopes) else None
    if node.get("arith") == "mul" and (_is_hundred(node.get("left")) or _is_hundred(node.get("right"))):
        value = node.get("right") if _is_hundred(node.get("left")) else node.get("left")
        return _abs_share_scope(value)
    return None


def _share_percent_scope(node: Any) -> str | None:
    """Return scope only for an explicit, proven share-derived percentage."""
    if not isinstance(node, dict):
        return None
    if node.get("arith") == "mul" and (
            _is_hundred(node.get("left")) or _is_hundred(node.get("right"))):
        value = node.get("right") if _is_hundred(node.get("left")) else node.get("left")
    elif node.get("arith") == "div":
        numerator = node.get("left")
        if not isinstance(numerator, dict) or numerator.get("arith") != "mul":
            return None
        if _is_hundred(numerator.get("left")):
            share_numerator = numerator.get("right")
        elif _is_hundred(numerator.get("right")):
            share_numerator = numerator.get("left")
        else:
            return None
        value = {"arith": "div", "left": share_numerator,
                 "right": node.get("right")}
    else:
        return None
    scope = _share_scope(value)
    if scope in {"share", "group_share"}:
        return scope
    unit = _scale(value)
    return unit if unit in {"share", "group_share"} else None


def _column_meaning(definition: Any) -> str | None:
    parts: list[str] = []
    window = _window_meaning(definition)
    if window:
        parts.append(window)
    scale = _scale(definition)
    abs_share = _abs_share_scope(definition)
    if abs_share:
        parts.append(_PROMPT["magnitude"].format(meaning=_SCALE_MEANINGS[scale or abs_share]))
    elif scale:
        parts.append(_SCALE_MEANINGS[scale])
    return "; ".join(parts) or None


def _definition_of(ref) -> Any:
    raw = getattr(ref, "raw", None)
    return raw.get("expr", raw) if isinstance(raw, dict) else raw


def _with_inner(node: Any, inner: dict[str, Any]) -> Any:
    """``node`` with each reference to an inner computed column replaced by
    that column's definition, so an outer column is read for what it returns."""
    if isinstance(node, dict):
        if set(node) == {"field"} and node["field"] in inner:
            return inner[node["field"]]
        return {k: _with_inner(v, inner) for k, v in node.items()}
    if isinstance(node, list):
        return [_with_inner(v, inner) for v in node]
    return node


def _returned_columns(call) -> list[tuple[str, Any, Any]]:
    """Every computed output column as (alias, definition, resolved definition).

    The resolved definition has the inner columns it references put in place."""
    inner = [(ref.alias, _definition_of(ref)) for ref in getattr(call, "projection_refs", None) or []]
    outer = getattr(call, "outer", None)
    if outer is None:
        return [(alias, definition, definition) for alias, definition in inner]
    definitions = dict(inner)
    returned = []
    for dim in getattr(outer, "dimension_refs", None) or []:
        # Outer dimensions are returned expressions too: substitute their inner
        # computed inputs so the narrator sees the formula and its actual unit.
        definition = _definition_of(dim)
        if getattr(dim, "is_bare", False) and isinstance(definition, str):
            definition = {"field": definition}
        definition = _with_inner(definition, definitions)
        returned.append((dim.alias, definition, definition))
    for ref in getattr(outer, "projection_refs", None) or []:
        definition = _definition_of(ref)
        returned.append((ref.alias, definition, _with_inner(definition, definitions)))
    return returned


def computed_columns_of(call) -> list[dict[str, Any]]:
    """Bug-11396: the planner's definition of every computed output column.

    Bug-11466: with an ``outer`` level only its columns are returned, so they
    carry the meaning. Bug-11556: an outer column is read with the inner
    definitions it references put in place, so arithmetic on an inner running
    total keeps that meaning while an aggregate over it does not. Inner
    definitions follow as lineage only, without a meaning of their own."""
    returned = [{"alias": alias, "definition": definition, "meaning": _column_meaning(resolved)}
                for alias, definition, resolved in _returned_columns(call)]
    if getattr(call, "outer", None) is None:
        return returned
    return returned + [
        {"alias": ref.alias, "definition": _definition_of(ref), "meaning": None, "lineage": True}
        for ref in getattr(call, "projection_refs", None) or []]


# The two decimals of the percentage preset (percent_2dp). A share that the
# query leaves as a ratio keeps its scale, so the same precision is four.
_SHARE_FORMATS = {"percent": "decimal_2dp", "group_percent": "decimal_2dp",
                  "share": "0.0000", "group_share": "0.0000"}


def computed_column_formats(call) -> dict[str, str]:
    """The display format of each computed share or percentage. A column that
    the plan rounds keeps the digits that were asked for."""
    formats = {}
    for alias, _definition, resolved in _returned_columns(call):
        fmt = _SHARE_FORMATS.get(_scale(resolved))
        if fmt and resolved.get("fn") != "round":
            formats[alias] = fmt
    return formats


def _computed_columns_block(computed_columns: list[dict[str, Any]]) -> str:
    def line(c: dict[str, Any]) -> str:
        meaning = c.get("meaning")
        prefix = f"  {c['alias']}: " + (f"{meaning}. " if meaning else "")
        return prefix + "Definition: " + json.dumps(
            c["definition"], default=str, sort_keys=True)

    block = "Computed columns (definitions from the query):\n" + "\n".join(
        line(c) for c in computed_columns if not c.get("lineage"))
    lineage = [line(c) for c in computed_columns if c.get("lineage")]
    if lineage:
        block += ("\nInner-level columns (lineage only, not returned; a returned "
                  "column of the same name is defined above):\n" + "\n".join(lineage))
    return block


_PERIOD_RULES = _PROMPT["period_rules"]


def _period_line(period: dict[str, Any]) -> str:
    kind = period.get("kind") or ""
    window = period.get("window") or ""
    reference = period.get("reference_date") or ""
    calendar = period.get("calendar") or ""
    date_field = period.get("date_field") or ""
    bits = [f"kind: {kind}", f"window: {window}", f"reference date: {reference}"]
    if calendar:
        bits.append(f"calendar: {calendar}")
    if date_field:
        bits.append(f"date field: {date_field}")
    return ", ".join(bits)


_AMBIGUITY_RULES = _PROMPT["ambiguity_rules"]


def _ambiguity_line(entry: dict[str, Any]) -> str:
    alternatives = ", ".join(str(a) for a in (entry.get("alternatives") or [])) or "none"
    reason = entry.get("reason") or ""
    line = f"  '{entry.get('term')}' -> {entry.get('chosen')} (alternatives: {alternatives})"
    return f"{line}; reason: {reason}" if reason else line


_CURRENCY_WARNING_RULES = _PROMPT["currency_warning_rules"]


def _currency_warning_line(entry: dict[str, Any]) -> str:
    dimension = entry.get("currency_dimension") or "not named"
    reason = entry.get("reason") or ""
    line = f"  {entry.get('measure')} (currency field: {dimension})"
    return f"{line}; {reason}" if reason else line


def _question_template_block(template: dict[str, Any] | None) -> str | None:
    """The modeller's question template the planner chose for this question.

    It tells the narrator what kind of question this is and how the modeller
    wants such answers presented. It never licenses a number that is not in
    the returned rows.
    """
    if not isinstance(template, dict):
        return None
    lines: list[str] = []
    description = template.get("description")
    if isinstance(description, str) and description.strip():
        lines.append(f"Question type ({template.get('id')}): {description.strip()}")
    instructions = template.get("narration_instructions")
    if isinstance(instructions, str) and instructions.strip():
        lines.append(instructions.strip())
    if not lines:
        return None
    return (
        _PROMPT["template"] + "\n".join(lines)
    )


def _currency_warning_block(currency_warnings: list[dict[str, Any]]) -> str:
    return "Mixed-currency measures reported by the planner:\n" + "\n".join(
        _currency_warning_line(entry) for entry in currency_warnings
    )


_EXPLICIT_RANKING_FACT_RULES = _PROMPT["explicit_ranking_fact_rules"]


def _prior_questions_line(prior_questions: list[str]) -> str:
    if not prior_questions:
        return ""
    return _PROMPT["prior_questions"].format(quoted=data_block(prior_questions))


def _has_explicit_ranking_facts(
    shape_trace: dict[str, Any] | None, fixtures: dict[str, Any] | None = None,
) -> bool:
    facts = shape_trace.get("narration_facts") if isinstance(shape_trace, dict) else None
    ranking = fixtures.get("ranking") if isinstance(fixtures, dict) else None
    if ranking is None and isinstance(facts, dict):
        ranking = facts.get("ranking")
    return bool(
        isinstance(ranking, dict)
        and ranking.get("limit_explicit") is True
        and isinstance(ranking.get("limit"), int)
        and ranking.get("limit") > 0
        and ranking.get("direction") in {"asc", "desc"}
    )


def _date_range_lines(
    date_ranges: dict[str, tuple[str, str]],
    shape_trace: dict[str, Any] | None,
    columns: list[str],
) -> list[str]:
    """One line for each time column: the periods returned and the dates asked for.

    A filter's dates say what a grouped period can cover, not what the data
    holds, so they never replace the first and last period of the rows.
    """
    lines = {column: f"  {column}: {first} to {last}" for column, (first, last) in date_ranges.items()}
    facts = shape_trace.get("narration_facts") if isinstance(shape_trace, dict) else None
    ranges = facts.get("date_range") if isinstance(facts, dict) else None
    if not isinstance(ranges, dict):
        return list(lines.values())
    # Bug-10646: the shape engine's validated coverage names the temporal
    # bucket columns itself; a column name is never re-checked for "date-ness".
    for column, bounds in ranges.items():
        if (
            not isinstance(column, str)
            or (column not in columns and column != "period")
            or not isinstance(bounds, (list, tuple))
            or len(bounds) != 2
            or any(bound is None for bound in bounds)
        ):
            continue
        returned = lines.get(column, f"  {column}: one period returned")
        lines[column] = f"{returned} (dates asked for: {bounds[0]} to {bounds[1]})"
    return list(lines.values())


def _trend_prose_example(
    sample_rows: list[dict], columns: list[str], fixtures: dict | None = None,
) -> str:
    """Quote the existing fixture extrema for an unambiguous single series.

    No role inference or numeric parsing belongs here. Grouped, sampled or
    incomplete results keep their rows and facts without this simple example.
    """
    if not fixtures or fixtures.get("truncated") or fixtures.get("row_count") != len(sample_rows):
        return ""
    periods = [r["name"] for r in fixtures.get("column_roles", []) if r.get("role") == "temporal"]
    measures = fixtures.get("measures") or {}
    if len(periods) != 1 or len(measures) != 1 or set(columns) != set(periods) | set(measures):
        return ""
    period_col, value_col = periods[0], next(iter(measures))
    stats = measures[value_col]
    bounds = (fixtures.get("observed_range") or {}).get(period_col) or {}
    low_row, high_row = stats.get("min_row"), stats.get("max_row")
    if (not bounds or not low_row or not high_row
            or stats.get("numeric_count") != len(sample_rows)):
        return ""
    # Each period must identify exactly one formatted row. Fixture row values
    # remain raw; quote their corresponding display cells without parsing them.
    by_period = {str(r.get(period_col)): r for r in sample_rows}
    if len(by_period) != len(sample_rows):
        return ""
    low = by_period.get(str(low_row.get(period_col)))
    high = by_period.get(str(high_row.get(period_col)))
    if low is None or high is None:
        return ""
    return _PROMPT["trend_range"].format(
        first=bounds["first"], last=bounds["last"], measure=value_col.replace("_", " "),
        low=low[value_col], low_period=low[period_col],
        high=high[value_col], high_period=high[period_col],
    )


def _build_format_block(
    columns: list[str],
    sample_rows: list[dict],
    output_format: str,
    is_empty: bool = False,
    has_dates: bool = False,
    truncated: bool = False,
    sample_capped: bool = False,
    sample_showing: int = 0,
    sample_total: int = 0,
    row_security_denied: bool = False,
    tie_cap_reached: bool = False,
    fixtures: dict[str, Any] | None = None,
) -> str:
    """Return task description + format instruction + concrete example for this turn.

    ``row_security_denied`` (Bug-8453) means the router reported the deny-all
    row-security sentinel for this execution. It takes priority over
    ``is_empty``: both produce zero usable rows, but only one of them is true
    to say out loud.

    ``truncated`` means a result cap left the answer partial (Bug-5351).
    ``tie_cap_reached`` distinguishes an unresolved ranking boundary from
    sentinel-proven overflow: further tied peers may exist, but are unproven.
    ``sample_capped`` means the narrator sees fewer rows than were materialized
    (R10): the narration prompt is capped at ``max_rows``.
    Guard selection (R10):
      * truncated only            -> ``_GUARD_TRUNCATED``
      * sample_capped only        -> ``_GUARD_NARRATOR_SAMPLED`` (denies a row
        cap; result is complete)
      * truncated + sample_capped -> ``_GUARD_TRUNCATED`` plus
        ``_GUARD_TRUNCATED_SAMPLED`` (row cap IS real, and additionally the
        narrator must not present shown-row readings as extremes of the
        returned rows, which extend to the cap)
    ``sample_showing`` / ``sample_total`` fill the "first N of M" disclosures.
    """
    if row_security_denied or is_empty:
        # Bug-8453: a row-security deny-all is a fact about the CALLER'S
        # PERMISSIONS, not about the business. Telling a user "there is no data
        # for that" when their policy grants them no rows is a false assertion,
        # and it also hides a misconfigured policy from the person best placed
        # to report it. Name the restriction; never guess at or describe the
        # rule contents (the agent is given rule IDS only, no predicate SQL).
        task = _PROMPT["denied" if row_security_denied else "empty"]
        if output_format == "markup":
            return task + _PROMPT["empty_markdown"]
        if output_format in ("html", "rich_html"):
            return task + _PROMPT["empty_html"]
        return task + _PROMPT["empty_plain"]

    guard = (
        _GUARD_NO_DERIVE
        + (_GUARD_DATE_RANGE if has_dates else "")
        + (
            _GUARD_RANKING_TIE_CAP if tie_cap_reached
            else _GUARD_TRUNCATED if truncated else ""
        )
        + (
            _GUARD_TRUNCATED_SAMPLED.format(
                showing=sample_showing, total=sample_total
            )
            if truncated and sample_capped
            else ""
        )
        + (
            _GUARD_NARRATOR_SAMPLED.format(
                showing=sample_showing, total=sample_total
            )
            if sample_capped and not truncated
            else ""
        )
    )
    task = (
        _PROMPT["task"]
        + guard + " " + _PROMPT["tone"]
    )

    trend_rules_apply = has_dates and len(sample_rows) > system_snapshot_get("agent.trend_threshold_rows")
    if trend_rules_apply:
        # R10 — whenever the narrator sees fewer rows than were materialized
        # (regardless of DB truncation), it must not be ordered to state
        # absolute extremes it cannot see; use the shown-rows-scoped variant.
        # Only when the narrator sees every materialized row are the plain
        # rules safe: extremes over the shown rows ARE extremes of the
        # returned result.
        task += (
            _TREND_SUMMARIZATION_INSTRUCTION_SAMPLED
            if sample_capped
            else _TREND_SUMMARIZATION_INSTRUCTION
        )

    # Trend summary rules prohibit enumerating every date/value, so ordinary
    # row-list examples are eligible only when trend rules do not apply.
    ordinary_example_rows = [] if trend_rules_apply else sample_rows
    example_key = "agent.rich_example_rows" if output_format == "rich_html" else "agent.example_rows"
    rows = ordinary_example_rows[:system_snapshot_get(example_key)]

    def _label(row: dict) -> str:
        return str(row.get(columns[0], "")) if columns else ""

    def _values(row: dict) -> str:
        return ", ".join(str(row.get(c, "")) for c in columns[1:]) if len(columns) > 1 else ""

    if output_format == "markup":
        if not rows:
            return task + _PROMPT["markdown_no_example"]
        lines = []
        for row in rows:
            lbl, vals = _label(row), _values(row)
            lines.append(f"**{lbl}:** {vals}" if vals else f"**{lbl}**")
        example = "\n".join(lines)
        return (
            task + _PROMPT["markdown"].format(
                example=data_block(example),
            )
        )

    if output_format == "html":
        if not rows:
            return task + _PROMPT["html_no_example"]
        lines = []
        for row in rows:
            lbl, vals = _label(row), _values(row)
            lines.append(
                f"<p><strong>{lbl}:</strong> {vals}</p>" if vals
                else f"<p><strong>{lbl}</strong></p>"
            )
        example = "\n".join(lines)
        return (
            task + _PROMPT["html"].format(
                example=data_block(example),
            )
        )

    if output_format == "rich_html":
        if not rows:
            return task + _PROMPT["rich_html_no_example"]
        first = rows[0]
        lbl, vals = _label(first), _values(first)
        header = f"<p><strong>{lbl}:</strong> {vals}</p>" if vals else f"<p><strong>{lbl}</strong></p>"
        if len(rows) > 1:
            li = "".join(
                f"<li><strong>{_label(r)}:</strong> {_values(r)}</li>" if _values(r)
                else f"<li>{_label(r)}</li>"
                for r in rows[1:]
            )
            example = f"{header}\n<ul>{li}</ul>"
        else:
            example = header
        return (
            task + _PROMPT["rich_html"].format(
                example=data_block(example),
            )
        )

    # plain / json — full-coverage prose sentence using all available sample rows,
    # except for trends where the TREND DATA SUMMARY RULES say not to list
    # every period: an example that lists them all would override that rule.
    if trend_rules_apply and not sample_capped:
        # Weaker models follow an example more reliably than a rule list, so
        # show one that obeys the trend rules (range + low/high) instead of
        # none. Only when the rows are complete: a sample-derived low/high
        # would contradict the sampled rules' "among the rows shown" framing.
        trend_example = _trend_prose_example(sample_rows, columns, fixtures)
        if trend_example:
            return (
                task + _PROMPT["trend"].format(
                    trend_example=data_block(trend_example),
                )
            )
    if ordinary_example_rows:
        def _prose_item(row: dict) -> str:
            lbl = _label(row)
            vals = _values(row)
            return _PROMPT["prose_item"].format(label=lbl, values=vals) if vals else lbl

        items = [_prose_item(r) for r in ordinary_example_rows]
        if len(items) == 1:
            example = _PROMPT["prose_single"].format(item=items[0])
        else:
            dim = columns[0].replace("_", " ") if columns and len(items) > 2 else ""
            lead = _PROMPT["breakdown"].format(dimension=dim) if dim else ""
            example = lead + _PROMPT["prose_list"].format(
                items=", ".join(items[:-1]), last=items[-1],
            )
        return (
            task + _PROMPT["plain_example"].format(
                example=data_block(example),
            )
        )
    return (
        task + _PROMPT["plain"]
    )





def _fixtures_scope_note(truncated: bool) -> str:
    """Bug-10269: fixtures computed from a capped result cover those rows only."""
    if not truncated:
        return ""
    return (
        _PROMPT["partial_fixtures"]
    )


def calculation_fallback_instruction(notice: str) -> str:
    """Return the conditional narration instruction for a declined calculation."""
    return _PROMPT["calculation_fallback"].format(notice=notice)


def narration_sample(rows: list[dict[str, Any]], max_rows: int) -> list[dict[str, Any]]:
    """Limit model-visible rows independently of the stored and judge samples."""
    return rows[:max_rows]


def _build_narrate_prompt(
    project_system_prompt: str,
    user_message: str,
    execution: QueryExecution,
    measure_formats: dict[str, str | None] | None = None,
    output_format: str = "plain",
    currency_symbol: str = "",
    currency_code: str = "",
    prior_questions: list[str] | None = None,
    shape_trace: dict[str, Any] | None = None,
    ambiguity: list[dict[str, Any]] | None = None,
    period: dict[str, Any] | None = None,
    fixtures: dict[str, Any] | None = None,
    eligible_shapes: list[dict[str, Any]] | None = None,
    fixed_presentation: dict[str, Any] | None = None,
    dump: bool = False,
    currency_warnings: list[dict[str, Any]] | None = None,
    question_template: dict[str, Any] | None = None,
    temporal_columns: set[str] | frozenset[str] | None = None,
    computed_columns: list[dict[str, Any]] | None = None,
    max_rows: int = DEFAULT_NARRATE_ROWS,
) -> tuple[str, str]:
    # A denied aggregate can still return a synthetic row, such as COUNT = 0.
    row_security_denied = bool(getattr(execution, "row_security_denied", False))
    sample = [] if row_security_denied else narration_sample(execution.rows, max_rows)
    labels = member_label_overrides(sample, getattr(execution, "chart_members", {}))
    if labels:
        sample = [{**row, **label} for row, label in zip(sample, labels)]
    total = execution.rows_returned
    full_row_count = len(execution.rows)
    showing = len(sample)

    # R10 — narrator truncation alignment. Two independent conditions can make
    # the narrator's view partial, and each needs its OWN, factually-accurate
    # disclosure (conflating them tells the user a false story either way):
    #   * execution_truncated — the DB hit a row cap; rows beyond it do NOT
    #     exist in the result. _GUARD_TRUNCATED: "limited by a row cap,
    #     complete data extends further" (TRUE only here).
    #   * sample_capped — the narration prompt shows fewer rows than were
    #     materialized (max_rows). Alone, it fires
    #     _GUARD_NARRATOR_SAMPLED ("first N of M of a COMPLETE result; do not
    #     claim a cap; never present sample-derived aggregates as exact").
    #     COMBINED with execution_truncated it fires _GUARD_TRUNCATED_SAMPLED
    #     instead because both disclosures are needed.
    # Every partial view therefore carries a disclosure whose wording matches
    # reality, closing the wrong-numbers-by-omission path in all three cases.
    #
    # sample_total: today rows_returned == len(rows) at the single
    # QueryExecution construction site (query.py), but this function's whole
    # job is partial-view disclosure, so it must not silently trust that
    # invariant. Taking the max means a future producer that pre-caps the
    # rows list while reporting a larger rows_returned still triggers the
    # sampled disclosure instead of an unguarded "summarise the sample" path.
    execution_truncated = bool(getattr(execution, "truncated", False))
    tie_cap_reached = (
        (getattr(execution, "ranking_boundary", None) or {}).get("tie_cap_reached") is True
    )
    sample_total = max(full_row_count, total)
    sample_capped = showing < sample_total
    effective_truncated = execution_truncated or sample_capped

    # ── answer information block ──────────────────────────────────────────
    formatted_sample, display_fixtures, shape_facts = prepare_narration_evidence(
        sample, execution.columns, measure_formats,
        fixtures=fixtures, shape_facts=_shape_facts_payload(shape_trace),
        currency_symbol=currency_symbol, currency_code=currency_code,
    )

    if row_security_denied:
        # Bug-8453: never state "no data" for a permissions denial.
        row_count = (
            _PROMPT["denied_rows"]
        )
    elif total == 0:
        row_count = "No data was found for this query."
    else:
        parts = [f"{total} rows returned"]
        if tie_cap_reached:
            parts.append(
                _PROMPT["tie_cap"]
            )
        elif execution_truncated:
            parts.append(
                _PROMPT["row_cap"]
            )
        if sample_capped:
            parts.append(
                f"showing {showing} of {sample_total} rows to the narrator"
            )
        elif not effective_truncated:
            parts.append("all shown")
        row_count = "; ".join(parts) + "."

    # ── date ranges ───────────────────────────────────────────────────────
    # Bug-5350 — compute the date span from the FULL result, not the truncated
    # narration sample, so the stated range is the data's real min/max rather
    # than the boundaries of the first N sorted rows.
    date_range_lines: list[str] = []
    if total > 0 and not row_security_denied:
        date_range_lines = _date_range_lines(extract_date_ranges(
            execution.rows, execution.columns,
            temporal_columns=temporal_columns,
            measure_columns=set(measure_formats or ()),
        ), shape_trace, execution.columns)

    # ── instruction block (first) ─────────────────────────────────────────
    fmt_block = _build_format_block(
        execution.columns, formatted_sample, output_format,
        is_empty=(total == 0), has_dates=bool(date_range_lines),
        truncated=execution_truncated,
        sample_capped=sample_capped,
        sample_showing=showing, sample_total=sample_total,
        row_security_denied=row_security_denied,
        tie_cap_reached=tie_cap_reached,
        fixtures=fixtures,
    )
    instr_parts = [fmt_block, _CONTROL_RECORD_INSTRUCTIONS]
    if dump:
        instr_parts.append(_DUMP_INSTRUCTIONS)
    if _has_explicit_ranking_facts(shape_trace, fixtures):
        instr_parts.append(_EXPLICIT_RANKING_FACT_RULES)
    if shape_trace:
        instr_parts.append(_SHAPE_FACT_RULES)
        shape_instructions = shape_trace.get("narration_instructions")
        if isinstance(shape_instructions, str) and shape_instructions.strip():
            instr_parts.append(
                _PROMPT["shape"]
                + shape_instructions.strip()
            )
    template_block = _question_template_block(question_template)
    if template_block:
        instr_parts.append(template_block)
    pq = _prior_questions_line(prior_questions or [])
    if pq:
        instr_parts.append(pq)
    if ambiguity:
        instr_parts.append(_AMBIGUITY_RULES)
    if period:
        instr_parts.append(_PERIOD_RULES)
    if computed_columns:
        instr_parts.append(_COMPUTED_COLUMN_RULES)
    if currency_warnings:
        instr_parts.append(_CURRENCY_WARNING_RULES)
    instr_parts.append(_PROMPT["quote"])
    instruction_block = "## Instructions\n\n" + "\n\n".join(instr_parts)

    # ── data block (second) ───────────────────────────────────────────────
    data_parts = [f"User question: {data_block(user_message)}", row_count]
    if ambiguity:
        data_parts.append(
            "Ambiguous terms resolved by the planner:\n"
            + data_block([_ambiguity_line(entry) for entry in ambiguity])
        )
    if period:
        data_parts.append("Period window: " + data_block(_period_line(period)))
    if computed_columns:
        data_parts.append(data_block(_computed_columns_block(computed_columns)))
    if currency_warnings:
        data_parts.append(data_block(_currency_warning_block(currency_warnings)))

    if date_range_lines:
        data_parts.append("Date range in the data:\n" + data_block(date_range_lines))

    if shape_facts:
        data_parts.append(
            "Deterministic shape facts for narration:\n"
            + data_block(shape_facts)
        )
    if display_fixtures:
        data_parts.append(
            "Deterministic fixtures (the only numbers Python computed)."
            + _fixtures_scope_note(execution_truncated) + "\n"
            + data_block(display_fixtures)
        )
    if dump:
        data_parts.append(
            f"rows_sent={showing}; row_count={total}. No fixtures exist."
        )
    elif fixed_presentation:
        data_parts.append(
            _PROMPT["presentation"]
            + data_block(fixed_presentation)
        )
    elif eligible_shapes:
        data_parts.append(
            _PROMPT["eligible"]
            + data_block(eligible_shapes)
        )

    body: dict[str, Any] = {
        "columns": execution.columns,
        "rows_returned": total,
        "sample_rows": formatted_sample,
    }
    data_parts.append(data_block(body))

    data_section = "## Data\n\n" + "\n\n".join(data_parts)

    return project_system_prompt, "\n\n".join([instruction_block, data_section])


async def narrate_answer(
    adapter: LLMAdapter,
    project_system_prompt: str,
    user_message: str,
    execution: QueryExecution,
    measure_formats: dict[str, str | None] | None = None,
    output_format: str = "plain",
    currency_symbol: str = "",
    currency_code: str = "",
    prior_questions: list[str] | None = None,
    shape_trace: dict[str, Any] | None = None,
    ambiguity: list[dict[str, Any]] | None = None,
    on_thinking=None,
    fixtures: dict[str, Any] | None = None,
    eligible_shapes: list[dict[str, Any]] | None = None,
    fixed_presentation: dict[str, Any] | None = None,
    dump: bool = False,
    currency_warnings: list[dict[str, Any]] | None = None,
    question_template: dict[str, Any] | None = None,
    temporal_columns: set[str] | frozenset[str] | None = None,
    computed_columns: list[dict[str, Any]] | None = None,
    period: dict[str, Any] | None = None,
    max_rows: int = DEFAULT_NARRATE_ROWS,
) -> str:
    system, user_prompt = _build_narrate_prompt(
        project_system_prompt, user_message, execution, measure_formats,
        max_rows=max_rows,
        output_format=output_format,
        currency_symbol=currency_symbol,
        currency_code=currency_code,
        prior_questions=prior_questions,
        shape_trace=shape_trace,
        ambiguity=ambiguity,
        period=period,
        fixtures=fixtures,
        eligible_shapes=eligible_shapes,
        fixed_presentation=fixed_presentation,
        dump=dump,
        currency_warnings=currency_warnings,
        question_template=question_template,
        temporal_columns=temporal_columns,
        computed_columns=computed_columns,
    )
    return (await adapter.complete(system, user_prompt, on_thinking=on_thinking)).strip()


async def narrate_answer_stream(
    adapter: LLMAdapter,
    project_system_prompt: str,
    user_message: str,
    execution: QueryExecution,
    publisher: "EventPublisher",
    measure_formats: dict[str, str | None] | None = None,
    output_format: str = "plain",
    currency_symbol: str = "",
    currency_code: str = "",
    prior_questions: list[str] | None = None,
    shape_trace: dict[str, Any] | None = None,
    ambiguity: list[dict[str, Any]] | None = None,
    on_thinking=None,
    fixtures: dict[str, Any] | None = None,
    eligible_shapes: list[dict[str, Any]] | None = None,
    fixed_presentation: dict[str, Any] | None = None,
    dump: bool = False,
    currency_warnings: list[dict[str, Any]] | None = None,
    question_template: dict[str, Any] | None = None,
    temporal_columns: set[str] | frozenset[str] | None = None,
    computed_columns: list[dict[str, Any]] | None = None,
    period: dict[str, Any] | None = None,
    max_rows: int = DEFAULT_NARRATE_ROWS,
) -> str:
    """Stream narration tokens through publisher, return full assembled text."""
    system, user_prompt = _build_narrate_prompt(
        project_system_prompt, user_message, execution, measure_formats,
        max_rows=max_rows,
        output_format=output_format,
        currency_symbol=currency_symbol,
        currency_code=currency_code,
        prior_questions=prior_questions,
        shape_trace=shape_trace,
        ambiguity=ambiguity,
        period=period,
        fixtures=fixtures,
        eligible_shapes=eligible_shapes,
        fixed_presentation=fixed_presentation,
        dump=dump,
        currency_warnings=currency_warnings,
        question_template=question_template,
        temporal_columns=temporal_columns,
        computed_columns=computed_columns,
    )
    from src.planning.control_record import REFUSE, split_narration

    chunks: list[str] = []
    pending = ""
    control_consumed = False
    strip_body_prefix = False
    # Bug-10111 (F01): a recognised refuse enters a terminal body-suppression
    # state. Later pipeline refusal handling owns the user-facing text; SSE must
    # never release the withheld body that followed the control record.
    body_suppressed = False
    # Closed before returning, so a stream left early (an error while
    # publishing) still records the usage the provider reported.
    async with contextlib.aclosing(
        adapter.stream_complete(system, user_prompt, on_thinking=on_thinking)
    ) as stream:
        async for token in stream:
            chunks.append(token)
            if body_suppressed:
                continue
            if control_consumed:
                if strip_body_prefix:
                    token = token.lstrip()
                    strip_body_prefix = not token
                if token:
                    await publisher.emit("narration.delta", text=token)
                continue
            pending += token
            split = split_narration(pending, final=False)
            if split.pending:
                continue
            body_suppressed = split.control is not None and split.control.action == REFUSE
            strip_body_prefix = split.control is not None and not split.answer_text
            if not body_suppressed and split.answer_text:
                await publisher.emit("narration.delta", text=split.answer_text)
            control_consumed = True
            pending = ""
    if not control_consumed and pending and not body_suppressed:
        # Bug-11469: a short answer with no newline is split and streamed the
        # same way as a first line, so its answer text is not dropped.
        await _emit_first_segment(publisher, pending)
    return "".join(chunks).strip()


async def _emit_first_segment(publisher: "EventPublisher", pending: str) -> bool:
    """Stream the answer text of the opening segment, without its control
    record. True withholds a recognised refusal's body."""
    from src.planning.control_record import REFUSE, split_narration
    split = split_narration(pending)
    if split.control is None:
        await publisher.emit("narration.delta", text=pending)
        return False
    if split.control.action == REFUSE:
        return True
    if split.answer_text:
        await publisher.emit("narration.delta", text=split.answer_text)
    return False




def _shape_facts_payload(shape_trace: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(shape_trace, dict):
        return None
    facts = shape_trace.get("narration_facts")
    if not isinstance(facts, dict):
        return None
    return {
        "shape": shape_trace.get("shape"),
        "chart_type": shape_trace.get("chart_type"),
        "output_mode": shape_trace.get("output_mode"),
        "quality_findings": shape_trace.get("quality_findings") or [],
        "notes": shape_trace.get("notes") or [],
        "narration_facts": facts,
    }
