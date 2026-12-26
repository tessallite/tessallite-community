"""Static route-scope contract: one analysis, three guards (test machinery).

Not a test module (pytest collects ``test_*.py`` only). It lives under
``shared/tests`` because model-service and query-router both use it; each
service passes its own ``src`` directory as an analysed root and its own
terminal authorization primitives.

The guards built on it answer three questions about every MOUNTED route:

* Bug-8588 - route AUTHORIZATION. A route that addresses a project (a
  ``{project_id}`` path segment, an off-marker path parameter, or a query /
  header / cookie parameter naming a project) must reach a terminal
  project-binding primitive, identified by the resolved callable's
  ``module:qualname``, with the route's own project parameter (or a parameter
  already proven to belong to it). ``get_current_user`` authenticates; it
  certifies nothing.
* Bug-8880 / Bug-8883 - CHAIN BINDING. Every route-shaped path segment below
  the project (``{model_id}``, ``{join_id}``, ``{level_id}`` ...) must be BOUND:
  code the route runs must constrain the query that reaches it by an
  already-bound parameter, transitively back to ``project_id``. Accepting
  ``project_id`` and ``model_id`` and never relating them binds nothing. The
  five idioms the API package uses (``ensure_model_in_project``, a private
  ``_get_model``, a private ``_get_scoped_model``, ``load_authorized_model``,
  an inline ``db.get(Model, ...)`` + project compare) are recognised because
  each reduces to the evidence shapes below, not by name.
* Bug-8931 - BODY FOREIGN KEYS. Every UUID-typed request-body field (nested
  models, lists and unions included) is treated as a parameter path
  (``body.attributes.attribute_id``) and must be bound the same way, or carry a
  reviewed treatment.

Evidence, per function and interprocedurally through analysed callees with
argument mapping (parameter PATHS such as ``body.target_id`` map through calls
and loops too):

  E2 same-statement predicate: one statement selects a row by its own id
     (``db.get(E, x)``, ``E.id == x``, ``E.id.in_(xs)``, a loader call) and
     holds an ownership predicate ``<X>.<col>_id == p`` whose column names
     ``p``: ``select(Join).where(Join.id == join_id, Join.model_id == model_id)``.
  E3 load-then-compare: ``v`` is loaded by id ``x`` and a compare relates
     ``v.<col>_id`` to ``p``: ``m = await db.get(Model, model_id); if m is None
     or m.project_id != project_id: raise``.
  identity-keyed ``_scope`` binders whose predicate is built dynamically.

A lookup KEY that is not a row id (``{version_number}``, ``{key}``) is bound
when it is used in a statement constrained by a bound parameter.

Fail closed: a source that does not parse (read as ``utf-8-sig``: two API
modules carry a BOM and a naive ``ast.parse`` raises), a handler whose
definition cannot be located, or an unrecognised route / annotation shape
raises ``ContractError`` rather than reading as covered.
"""
from __future__ import annotations

import ast
import builtins
import inspect
import pathlib
import re
import types
import typing
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from fastapi.routing import APIRoute, APIWebSocketRoute
from pydantic import AwareDatetime, BaseModel, NaiveDatetime
from starlette.routing import Mount, Route, WebSocketRoute

TESSALLITE_DIR = pathlib.Path(__file__).resolve().parents[2]
SHARED_ROOT = TESSALLITE_DIR / "shared"
PATH_PARAM = re.compile(r"\{([^{}:]+)(?::[^{}]+)?\}")
MAX_DEPTH = 6


def service_src(service: str) -> pathlib.Path:
    return TESSALLITE_DIR / "services" / service / "src"


class ContractError(AssertionError):
    """An enumeration or analysis step met a shape it cannot prove. Raised,
    never swallowed, so the guard fails closed rather than reading covered."""


# ---------------------------------------------------------------------------
# Route enumeration
# ---------------------------------------------------------------------------

_IGNORED_LEAF = (Route, WebSocketRoute, APIWebSocketRoute)


def iter_api_routes(routes: Iterable[Any]) -> list[APIRoute]:
    out: list[APIRoute] = []
    for route in routes:
        if isinstance(route, APIRoute):
            out.append(route)
        elif isinstance(route, Mount) or hasattr(route, "routes"):
            out.extend(iter_api_routes(getattr(route, "routes", None) or []))
        elif isinstance(route, _IGNORED_LEAF):
            continue
        else:
            raise ContractError(f"unrecognised route object {route!r}")
    return out


def path_params(route: APIRoute) -> list[str]:
    return PATH_PARAM.findall(route.path)


def endpoint_identity(route: APIRoute) -> str:
    fn = inspect.unwrap(route.endpoint)
    return f"{fn.__module__}:{fn.__qualname__}"


def route_key(route: APIRoute) -> str:
    return f"{','.join(sorted(route.methods))} {route.path}"


# ---------------------------------------------------------------------------
# Source access - utf-8-sig, fail closed
# ---------------------------------------------------------------------------

_MODULE_AST: dict[str, ast.Module] = {}


def parse_source_file(path: str | pathlib.Path) -> ast.Module:
    key = str(pathlib.Path(path).resolve())
    cached = _MODULE_AST.get(key)
    if cached is not None:
        return cached
    try:
        text = pathlib.Path(path).read_text(encoding="utf-8-sig")
        tree = ast.parse(text, filename=key)
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as exc:
        raise ContractError(f"cannot parse {path}: {exc}") from exc
    _MODULE_AST[key] = tree
    return tree


def is_analysed(fn: Any, roots: Iterable[pathlib.Path]) -> bool:
    if not (inspect.isfunction(fn) or inspect.ismethod(fn)):
        return False  # builtins, C functions, test doubles
    code = fn.__code__
    path = pathlib.Path(code.co_filename).resolve()
    return any(root == path or root in path.parents for root in roots)


def function_node(fn: Any) -> ast.FunctionDef | ast.AsyncFunctionDef:
    fn = inspect.unwrap(fn)
    code = getattr(fn, "__code__", None)
    if not isinstance(code, types.CodeType):
        raise ContractError(f"no code object for {fn!r}")
    tree = parse_source_file(code.co_filename)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != code.co_name:
            continue
        first = min([node.lineno] + [d.lineno for d in node.decorator_list])
        if first == code.co_firstlineno or node.lineno == code.co_firstlineno:
            return node
    raise ContractError(
        f"cannot locate the definition of {fn.__module__}:{fn.__qualname__} "
        f"in {code.co_filename}:{code.co_firstlineno}"
    )


def param_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    a = node.args
    return [p.arg for p in (*a.posonlyargs, *a.args, *a.kwonlyargs)]


# ---------------------------------------------------------------------------
# Callee resolution
# ---------------------------------------------------------------------------


def resolve_callee(func: ast.expr, fn_globals: dict) -> Any:
    """The object a call's ``func`` expression names, or None."""
    if isinstance(func, ast.Name):
        if func.id in fn_globals:
            return fn_globals[func.id]
        return getattr(builtins, func.id, None)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        base = fn_globals.get(func.value.id)
        if isinstance(base, (types.ModuleType, type)):
            return getattr(base, func.attr, None)
    return None


def identity_of(obj: Any) -> str:
    try:
        obj = inspect.unwrap(obj) if callable(obj) else obj
    except ValueError:
        pass
    module = getattr(obj, "__module__", None)
    qual = getattr(obj, "__qualname__", None) or getattr(obj, "__name__", None)
    if not module or not qual:
        return f"<unidentifiable:{obj!r}>"
    return f"{module}:{qual}"


def call_argument_map(
    call: ast.Call,
    callee_node: ast.FunctionDef | ast.AsyncFunctionDef | None,
    kwarg_dicts: dict[str, dict[str, ast.expr]] | None = None,
) -> dict[str, ast.expr]:
    """Callee parameter name -> caller argument expression. ``**name`` is
    expanded when ``name`` is a local built as ``dict(k=v, ...)`` or a
    ``{"k": v}`` literal."""
    mapping: dict[str, ast.expr] = {}
    if callee_node is not None:
        a = callee_node.args
        positional = [p.arg for p in (*a.posonlyargs, *a.args)]
        for index, arg in enumerate(call.args):
            if isinstance(arg, ast.Starred):
                break
            if index < len(positional):
                mapping[positional[index]] = arg
    for kw in call.keywords:
        if kw.arg is not None:
            mapping[kw.arg] = kw.value
        elif isinstance(kw.value, ast.Name) and kwarg_dicts and kw.value.id in kwarg_dicts:
            for key, value in kwarg_dicts[kw.value.id].items():
                mapping.setdefault(key, value)
    return mapping


def _kwarg_dicts(node) -> dict[str, dict[str, ast.expr]]:
    out: dict[str, dict[str, ast.expr]] = {}
    for sub in ast.walk(node):
        if not isinstance(sub, (ast.Assign, ast.AnnAssign)) or sub.value is None:
            continue
        targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
        if len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        value = sub.value
        entries: dict[str, ast.expr] = {}
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "dict":
            entries = {kw.arg: kw.value for kw in value.keywords if kw.arg}
        elif isinstance(value, ast.Dict):
            entries = {
                k.value: v for k, v in zip(value.keys, value.values)
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            }
        if entries:
            out[targets[0].id] = entries
    return out


# ---------------------------------------------------------------------------
# Parameter paths
# ---------------------------------------------------------------------------

_WRAPPER_CALLS = frozenset({
    "str", "UUID", "uuid.UUID", "_as_uuid", "as_uuid", "_uuid",
    "list", "set", "tuple", "frozenset", "sorted",
})


def _unwrap(expr: ast.expr) -> ast.expr:
    """Peel ``await``, ``str(x)``, ``UUID(x)``, ``_as_uuid(x)``, ``x.lower()``."""
    while True:
        if isinstance(expr, ast.Await):
            expr = expr.value
            continue
        if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
            expr = expr.values[0]  # ``ids or []``
            continue
        if isinstance(expr, ast.Call) and len(expr.args) == 1 and not expr.keywords:
            name = ast.unparse(expr.func)
            if name in _WRAPPER_CALLS or name.endswith("_as_uuid"):
                expr = expr.args[0]
                continue
        if (
            isinstance(expr, ast.Call) and not expr.args and not expr.keywords
            and isinstance(expr.func, ast.Attribute) and expr.func.attr == "lower"
        ):
            expr = expr.func.value
            continue
        return expr


def _root(path: str) -> str:
    return path.split(".", 1)[0]


def _is_ownership_column(attr: str) -> bool:
    return attr != "id" and attr.endswith("_id")


def column_names_parameter(column: str, param: str) -> bool:
    """Does an ownership column plausibly hold the parameter's entity?
    ``model_id``~``model_id``, ``data_source_id``~``source_id``,
    ``source_table_id``~``table_id``, ``model_id``~``body.model_id``. A
    ``.project_id`` compared with a ``model_id`` binds nothing."""
    leaf = param.rsplit(".", 1)[-1]
    return column == leaf or column.endswith("_" + leaf) or leaf.endswith("_" + column)


@dataclass
class FunctionEvidence:
    """What one function proves, over its own PARAMETER PATHS."""

    params: list[str]
    pairs: set[tuple[str, str]] = field(default_factory=set)
    terminal_params: dict[str, set[str]] = field(default_factory=dict)
    # Parameters whose row the function loads by its own id (a loader such as
    # ``dismiss_alert(db, alert_id=...)`` returns that row to its caller).
    selected: set[str] = field(default_factory=set)
    # (x, p): ``x`` is a lookup key in a statement constrained by an ownership
    # predicate on ``p``. Accepted only for NON-UUID path segments.
    filter_pairs: set[tuple[str, str]] = field(default_factory=set)
    # Parameter paths passed as the reference of an identity-keyed body-FK
    # binder (``ensure_ref_in_model(ref_id=body.target_id, ...)``).
    binder_refs: set[str] = field(default_factory=set)


_SCOPED_RECORD_LOADER = "shared.db.scoped_record:load_scoped_record"


class Analyzer:
    """Interprocedural, memoised evidence extraction."""

    def __init__(
        self,
        roots: Iterable[pathlib.Path],
        terminals: frozenset[str] = frozenset(),
        binders: dict[str, tuple[tuple[str, str], ...]] | None = None,
        statement_model_scopers: frozenset[str] = frozenset(),
    ):
        self.roots = tuple(pathlib.Path(r).resolve() for r in roots)
        self.terminals = terminals
        # Identity-keyed binders whose ownership predicate is built dynamically,
        # so E2/E3 cannot see it: (child_param, parent_param) in the binder's
        # own parameter names.
        self.binders = binders or {}
        # A call to one of these also scopes the row selected in its statement
        # to its ``model_id`` (``scoped_select(E, model_id=m, ...)``).
        self.statement_model_scopers = statement_model_scopers
        self._memo: dict[tuple[str, int], FunctionEvidence] = {}
        self._in_progress: set[tuple[str, int]] = set()

    def evidence(self, fn: Any, depth: int = 0) -> FunctionEvidence:
        fn = inspect.unwrap(fn)
        node = function_node(fn)
        key = (fn.__code__.co_filename, node.lineno)
        if key in self._memo:
            return self._memo[key]
        params = param_names(node)
        if key in self._in_progress or depth > MAX_DEPTH:
            return FunctionEvidence(params)  # recursion / depth: no proof
        self._in_progress.add(key)
        try:
            result = self._analyse(fn, node, params, depth)
        finally:
            self._in_progress.discard(key)
        self._memo[key] = result
        return result

    # -- core ----------------------------------------------------------------

    def _analyse(self, fn, node, params, depth) -> FunctionEvidence:
        fn_globals = getattr(fn, "__globals__", {})
        param_set = set(params)
        ev = FunctionEvidence(params)
        pairs: set[tuple[str, str]] = set()
        kwarg_dicts = _kwarg_dicts(node)
        aliases: dict[str, set[str]] = {p: {p} for p in param_set}
        dump_aliases: set[str] = set()
        loaded: dict[str, set[str]] = {}

        def is_dump_copy(expr: ast.expr) -> bool:
            return (
                isinstance(expr, ast.Call) and not expr.args and not expr.keywords
                and isinstance(expr.func, ast.Attribute) and expr.func.attr == "copy"
                and isinstance(expr.func.value, ast.Name) and expr.func.value.id in dump_aliases
            )

        def path_of(expr: ast.expr) -> set[str]:
            """Parameter paths an expression IS: a (wrapped) alias, an
            attribute chain rooted at one (``body.attributes.attribute_id``),
            a dump of one (``body.model_dump(...)``), or a constant-key read
            of a dump (``updates["calendar_table_id"]``, ``updates.get(...)``)."""
            expr = _unwrap(expr)
            chain: list[str] = []
            while True:
                if isinstance(expr, ast.Attribute):
                    chain.append(expr.attr)
                    expr = expr.value
                elif (
                    isinstance(expr, ast.Subscript)
                    and isinstance(expr.slice, ast.Constant) and isinstance(expr.slice.value, str)
                ):
                    chain.append(expr.slice.value)
                    expr = expr.value
                elif (
                    isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
                    and expr.func.attr in ("get", "pop") and expr.args
                    and isinstance(expr.args[0], ast.Constant) and isinstance(expr.args[0].value, str)
                ):
                    chain.append(expr.args[0].value)
                    expr = expr.func.value
                elif (
                    isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
                    and expr.func.attr in ("model_dump", "dict")
                ):
                    expr = expr.func.value
                elif is_dump_copy(expr):
                    expr = expr.func.value
                else:
                    break
            if not isinstance(expr, ast.Name) or expr.id not in aliases:
                return set()
            suffix = "".join("." + part for part in reversed(chain))
            return {base + suffix for base in aliases[expr.id]}

        def operand_params(expr: ast.expr) -> set[str]:
            """A compare operand's parameter paths; ``v.id`` of a loaded row
            stands for the parameters that row was loaded by."""
            bare = _unwrap(expr)
            if (
                isinstance(bare, ast.Attribute) and bare.attr == "id"
                and isinstance(bare.value, ast.Name) and bare.value.id in loaded
            ):
                return set(loaded[bare.value.id])
            return path_of(expr)

        # Aliases: plain copies, wrapped copies, loop targets, comprehension
        # targets (``for a in body.attributes`` makes ``a`` = body.attributes).
        for _ in range(4):
            before = {k: set(v) for k, v in aliases.items()}
            dumps_before = set(dump_aliases)
            for sub in ast.walk(node):
                if isinstance(sub, ast.Assign) and len(sub.targets) == 1 and isinstance(sub.targets[0], ast.Name):
                    target, value = sub.targets[0].id, sub.value
                elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name) and sub.value is not None:
                    target, value = sub.target.id, sub.value
                elif isinstance(sub, (ast.For, ast.AsyncFor, ast.comprehension)) and isinstance(sub.target, ast.Name):
                    target, value = sub.target.id, sub.iter
                else:
                    continue
                if target in param_set:
                    continue
                found = path_of(value)
                if found:
                    aliases.setdefault(target, set()).update(found)
                    bare = _unwrap(value)
                    if (
                        isinstance(bare, ast.Name) and bare.id in dump_aliases
                        or isinstance(bare, ast.Call) and isinstance(bare.func, ast.Attribute)
                        and bare.func.attr in ("model_dump", "dict")
                        or is_dump_copy(bare)
                    ):
                        dump_aliases.add(target)
            if before == aliases and dumps_before == dump_aliases:
                break

        # Callee evidence, once per call node.
        call_info: dict[int, tuple[str, dict[str, ast.expr], FunctionEvidence | None]] = {}
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            callee = resolve_callee(sub.func, fn_globals)
            if callee is None or not callable(callee):
                continue
            ident = identity_of(callee)
            special = (
                ident in self.binders
                or ident in self.terminals
                or ident in self.statement_model_scopers
                or ident == _SCOPED_RECORD_LOADER
            )
            callee_node = None
            if special or is_analysed(callee, self.roots):
                try:
                    # Special callees are not analysed, but their signature
                    # still maps positional arguments.
                    callee_node = function_node(callee)
                except ContractError:
                    callee_node = None
            if callee_node is None and not special:
                continue
            argmap = call_argument_map(sub, callee_node, kwarg_dicts)
            sub_ev = (
                self.evidence(callee, depth + 1)
                if callee_node is not None and not special else None
            )
            call_info[id(sub)] = (ident, argmap, sub_ev)

        def mapped(argmap: dict[str, ast.expr], callee_path: str) -> set[str]:
            root, _, rest = callee_path.partition(".")
            expr = argmap.get(root)
            if expr is None:
                return set()
            base = operand_params(expr)
            return {b + ("." + rest if rest else "") for b in base}

        def call_children(call: ast.Call) -> set[str]:
            """Caller parameter paths a call proves or loads (and returns)."""
            info = call_info.get(id(call))
            if info is None:
                return set()
            ident, argmap, sub_ev = info
            out: set[str] = set()
            if ident == _SCOPED_RECORD_LOADER:
                out |= mapped(argmap, "record_id")
            elif ident in self.binders:
                for child_p, _parent_p in self.binders[ident]:
                    out |= mapped(argmap, child_p)
            elif sub_ev is not None:
                for child_p, _parent_p in sub_ev.pairs:
                    out |= mapped(argmap, child_p)
                for selected_p in sub_ev.selected:
                    out |= mapped(argmap, selected_p)
            return out

        def identity_selected(expr: ast.expr) -> set[str]:
            """Parameter paths whose ROW the expression selects by its own id:
            ``db.get(E, x)``, ``E.id == x``, ``E.id.in_(xs)``, ``filter_by(id=x)``,
            a loader call that proves ``x``, or the owner column of an already
            loaded row (``Model.id == log.model_id`` selects the log's owner)."""
            out: set[str] = set()
            for sub in ast.walk(expr):
                if isinstance(sub, ast.Call):
                    func = sub.func
                    if isinstance(func, ast.Attribute) and func.attr == "get" and len(sub.args) >= 2:
                        out |= operand_params(sub.args[1])
                    if (
                        isinstance(func, ast.Attribute) and func.attr == "in_"
                        and isinstance(func.value, ast.Attribute) and func.value.attr == "id"
                        and sub.args
                    ):
                        out |= operand_params(sub.args[0])
                    if isinstance(func, ast.Attribute) and func.attr == "filter_by":
                        for kw in sub.keywords:
                            if kw.arg == "id":
                                out |= operand_params(kw.value)
                    out |= call_children(sub)
                elif isinstance(sub, ast.Compare):
                    operands = [sub.left, *sub.comparators]
                    for i, left in enumerate(operands):
                        for right in operands[i + 1:]:
                            for a, b in ((left, right), (right, left)):
                                a = _unwrap(a)
                                if not (isinstance(a, ast.Attribute) and a.attr == "id"):
                                    continue
                                if isinstance(a.value, ast.Name) and (a.value.id in loaded or a.value.id in aliases):
                                    continue  # ``v.id == x`` compares, it does not select
                                out |= operand_params(b)
                                b = _unwrap(b)
                                if (
                                    isinstance(b, ast.Attribute) and _is_ownership_column(b.attr)
                                    and isinstance(b.value, ast.Name) and b.value.id in loaded
                                ):
                                    out |= loaded[b.value.id]
            return out

        # Loaded rows: v -> parameter paths whose row the assigned expression
        # selects, followed through intermediate locals.
        assignments: list[tuple[list[ast.expr], ast.expr]] = []
        for sub in ast.walk(node):
            if isinstance(sub, (ast.Assign, ast.AnnAssign)):
                targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
                if sub.value is not None:
                    assignments.append((list(targets), sub.value))
            elif isinstance(sub, (ast.For, ast.AsyncFor, ast.comprehension)):
                assignments.append(([sub.target], sub.iter))
            elif isinstance(sub, ast.NamedExpr):
                assignments.append(([sub.target], sub.value))
            elif isinstance(sub, (ast.With, ast.AsyncWith)):
                for item in sub.items:
                    if item.optional_vars is not None:
                        assignments.append(([item.optional_vars], item.context_expr))
        for _ in range(5):
            before = {k: set(v) for k, v in loaded.items()}
            for targets, value in assignments:
                names = identity_selected(value)
                for inner in ast.walk(value):
                    if isinstance(inner, ast.Name) and inner.id in loaded:
                        names |= loaded[inner.id]
                if not names:
                    continue
                for target in targets:
                    for t in ast.walk(target):
                        if isinstance(t, ast.Name) and t.id not in aliases:
                            loaded.setdefault(t.id, set()).update(names)
            if before == loaded:
                break

        def owner_column(expr: ast.expr) -> tuple[str, str | None] | None:
            """(column, loaded row or None) for ``X.col_id`` operands. A
            parameter path (``body.model_id``) is a value, not a column."""
            expr = _unwrap(expr)
            if isinstance(expr, ast.Attribute) and _is_ownership_column(expr.attr):
                if path_of(expr):
                    return None
                base = expr.value
                var = base.id if isinstance(base, ast.Name) and base.id in loaded else None
                return expr.attr, var
            return None

        def predicates_in(expr: ast.expr) -> set[str]:
            """Parameter paths an expression holds an ownership predicate on:
            ``X.model_id == model_id``, ``filter_by(model_id=...)``, or a
            model-scoping call's ``model_id``. Loaded-row compares are E3."""
            found: set[str] = set()
            for sub in ast.walk(expr):
                if isinstance(sub, ast.Compare):
                    operands = [sub.left, *sub.comparators]
                    for i, left in enumerate(operands):
                        for right in operands[i + 1:]:
                            for a, b in ((left, right), (right, left)):
                                owner = owner_column(a)
                                if owner is None or owner[1] is not None:
                                    continue
                                found |= {
                                    p for p in operand_params(b)
                                    if column_names_parameter(owner[0], p)
                                }
                elif isinstance(sub, ast.Call):
                    info = call_info.get(id(sub))
                    if info is not None and info[0] in self.statement_model_scopers:
                        found |= mapped(info[1], "model_id")
                    if info is not None and info[0] == _SCOPED_RECORD_LOADER:
                        for key, value in info[1].items():
                            if _is_ownership_column(key):
                                found |= {
                                    p for p in operand_params(value)
                                    if column_names_parameter(key, p)
                                }
                    if isinstance(sub.func, ast.Attribute) and sub.func.attr == "filter_by":
                        for kw in sub.keywords:
                            if kw.arg and _is_ownership_column(kw.arg):
                                found |= {
                                    p for p in operand_params(kw.value)
                                    if column_names_parameter(kw.arg, p)
                                }
            return found

        # A local holding a predicate (``scope = Route.project_id ==
        # project_id``) carries it into the statement that uses it.
        predicate_vars: dict[str, set[str]] = {}
        for targets, value in assignments:
            held = predicates_in(value)
            if held and len(targets) == 1 and isinstance(targets[0], ast.Name):
                predicate_vars.setdefault(targets[0].id, set()).update(held)

        all_selected: set[str] = set()
        filter_pairs: set[tuple[str, str]] = set()
        for stmt in _simple_statements(node):
            predicates: set[str] = set()
            selected: set[str] = set()
            named: set[str] = set()
            for expr in _statement_expressions(stmt):
                predicates |= predicates_in(expr)
                selected |= identity_selected(expr)
                for sub in ast.walk(expr):
                    if isinstance(sub, ast.Name) and sub.id in predicate_vars:
                        predicates |= predicate_vars[sub.id]
                    if isinstance(sub, (ast.Name, ast.Attribute)):
                        named |= path_of(sub)
                    if not isinstance(sub, ast.Compare):
                        continue
                    # E3: a loaded row's owner column compared with a parameter.
                    operands = [sub.left, *sub.comparators]
                    for i, left in enumerate(operands):
                        for right in operands[i + 1:]:
                            for a, b in ((left, right), (right, left)):
                                owner = owner_column(a)
                                if owner is None or owner[1] is None:
                                    continue
                                col, var = owner
                                other = _unwrap(b)
                                if (
                                    isinstance(other, ast.Attribute) and other.attr == col
                                    and isinstance(other.value, ast.Name) and other.value.id in loaded
                                    and other.value.id != var
                                ):
                                    # Same owner column on two loaded rows
                                    # (``conn.project_id != model.project_id``):
                                    # the rows share an owner, so each is bound
                                    # wherever the other is.
                                    for child in loaded[var]:
                                        for peer in loaded[other.value.id]:
                                            if child != peer:
                                                pairs.add((child, peer))
                                    continue
                                for parent in operand_params(b):
                                    if not column_names_parameter(col, parent):
                                        continue
                                    for child in loaded[var]:
                                        if child != parent:
                                            pairs.add((child, parent))
                                            pairs.add((parent, child))
            all_selected |= selected
            # E2: the row selected in this statement is constrained by the
            # ownership predicate in the same statement.
            for parent in predicates:
                for child in selected:
                    if child != parent:
                        pairs.add((child, parent))
                for child in named:
                    if child != parent:
                        filter_pairs.add((child, parent))

        # Interprocedural: binders, analysed callees, terminals.
        binder_refs: set[str] = set()
        for sub in ast.walk(node):
            info = call_info.get(id(sub)) if isinstance(sub, ast.Call) else None
            if info is None:
                continue
            ident, argmap, sub_ev = info
            if ident in self.terminals:
                ev.terminal_params.setdefault(ident, set())
                for expr in argmap.values():
                    for p in operand_params(expr):
                        ev.terminal_params.setdefault(ident, set()).add(p)
                continue
            if ident == _SCOPED_RECORD_LOADER:
                for child in mapped(argmap, "record_id"):
                    binder_refs.add(child)
                    for key, value in argmap.items():
                        if not _is_ownership_column(key):
                            continue
                        for parent in operand_params(value):
                            if column_names_parameter(key, parent) and child != parent:
                                pairs.add((child, parent))
                        owner = owner_column(value)
                        if owner is not None and owner[1] is not None and owner[0] == key:
                            for peer in loaded[owner[1]]:
                                if child != peer:
                                    pairs.add((child, peer))
                continue
            if ident in self.binders:
                for child_p, parent_p in self.binders[ident]:
                    for child in mapped(argmap, child_p):
                        binder_refs.add(child)
                        for parent in mapped(argmap, parent_p):
                            if child != parent:
                                pairs.add((child, parent))
                continue
            if sub_ev is None:
                continue
            for child_p, parent_p in sub_ev.pairs:
                for child in mapped(argmap, child_p):
                    for parent in mapped(argmap, parent_p):
                        if child != parent:
                            pairs.add((child, parent))
            for child_p, parent_p in sub_ev.filter_pairs:
                for child in mapped(argmap, child_p):
                    for parent in mapped(argmap, parent_p):
                        if child != parent:
                            filter_pairs.add((child, parent))
            for ref in sub_ev.binder_refs:
                binder_refs |= mapped(argmap, ref)
            for term, callee_params in sub_ev.terminal_params.items():
                ev.terminal_params.setdefault(term, set())
                for cp in callee_params:
                    for p in mapped(argmap, cp):
                        ev.terminal_params.setdefault(term, set()).add(p)

        def own(path: str) -> bool:
            return _root(path) in param_set

        ev.pairs = {(c, p) for c, p in pairs if own(c) and own(p)}
        ev.filter_pairs = {(c, p) for c, p in filter_pairs if own(c) and own(p)}
        ev.selected = {p for p in all_selected if own(p)}
        ev.binder_refs = {p for p in binder_refs if own(p)}
        for key in list(ev.terminal_params):
            ev.terminal_params[key] = {p for p in ev.terminal_params[key] if own(p)}
        return ev


def _simple_statements(node) -> Iterable[ast.stmt]:
    for sub in ast.walk(node):
        if isinstance(sub, ast.stmt) and sub is not node:
            yield sub


def _statement_expressions(stmt: ast.stmt) -> list[ast.expr]:
    """The expressions a statement evaluates itself (not its nested body)."""
    if isinstance(stmt, ast.Assign):
        return [stmt.value]
    if isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
        return [stmt.value] if stmt.value is not None else []
    if isinstance(stmt, (ast.Expr, ast.Return)):
        return [stmt.value] if stmt.value is not None else []
    if isinstance(stmt, (ast.If, ast.While, ast.Assert)):
        return [stmt.test]
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        return [stmt.iter]
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return [item.context_expr for item in stmt.items]
    return []


# ---------------------------------------------------------------------------
# Route-level evidence
# ---------------------------------------------------------------------------


def dependency_calls(route: APIRoute) -> list[Callable]:
    out: list[Callable] = []

    def walk(dependant):
        for dep in dependant.dependencies:
            if dep.call is not None:
                out.append(dep.call)
            walk(dep)

    walk(route.dependant)
    return out


def request_params(route: APIRoute) -> dict[str, str]:
    """name -> location for every request parameter in the dependency tree."""
    out: dict[str, str] = {}

    def walk(dependant):
        for loc, params in (
            ("path", dependant.path_params), ("query", dependant.query_params),
            ("header", dependant.header_params), ("cookie", dependant.cookie_params),
            ("body", dependant.body_params),
        ):
            for p in params:
                out.setdefault(p.alias or p.name, loc)
        for dep in dependant.dependencies:
            walk(dep)

    walk(route.dependant)
    return out


def route_evidence(analyzer: Analyzer, route: APIRoute) -> FunctionEvidence:
    """Union of the handler's and every dependency's evidence. Dependencies
    receive request parameters BY NAME, so their parameter names are the
    request's names. The handler is always analysed; a dependency outside the
    analysed roots contributes only if it is itself a terminal."""
    merged = FunctionEvidence(list(request_params(route)))
    handler = inspect.unwrap(route.endpoint)
    for fn in [handler, *dependency_calls(route)]:
        try:
            unwrapped = inspect.unwrap(fn)
        except ValueError:
            unwrapped = fn
        ident = identity_of(unwrapped)
        if ident in analyzer.terminals:
            try:
                names = inspect.signature(unwrapped).parameters
            except (TypeError, ValueError):
                names = {}
            merged.terminal_params.setdefault(ident, set()).update(names)
            continue
        if unwrapped is not handler and not is_analysed(unwrapped, analyzer.roots):
            continue
        ev = analyzer.evidence(unwrapped)
        merged.pairs |= ev.pairs
        merged.filter_pairs |= ev.filter_pairs
        merged.selected |= ev.selected
        merged.binder_refs |= ev.binder_refs
        for k, v in ev.terminal_params.items():
            merged.terminal_params.setdefault(k, set()).update(v)
    return merged


def non_uuid_path_params(route: APIRoute) -> set[str]:
    return {
        param.alias or param.name
        for param in route.dependant.path_params
        if param.field_info.annotation is not uuid.UUID
    }


def bound_parameters(pairs: Iterable[tuple[str, str]], root: str = "project_id") -> set[str]:
    pairs = set(pairs)
    bound = {root}
    changed = True
    while changed:
        changed = False
        for child, parent in pairs:
            if parent in bound and child not in bound:
                bound.add(child)
                changed = True
    return bound


def route_bound_parameters(ev: FunctionEvidence, route: APIRoute, root: str = "project_id") -> set[str]:
    keys = non_uuid_path_params(route)
    pairs = set(ev.pairs) | {(c, p) for c, p in ev.filter_pairs if c in keys}
    return bound_parameters(pairs, root)


# ---------------------------------------------------------------------------
# Body fields (Bug-8931)
# ---------------------------------------------------------------------------


def uuid_body_fields(annotation: Any, prefix: str, _seen: frozenset = frozenset()) -> list[str]:
    """Dotted paths of every UUID-typed field reachable in a body annotation
    (lists, sets, tuples, mappings, unions and nested models are transparent). Fails
    closed on a shape it cannot see through."""
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if annotation is None or annotation is type(None):
        return []
    if annotation is uuid.UUID:
        return [prefix]
    if isinstance(annotation, (typing.ForwardRef, str)):
        raise ContractError(f"unresolved forward reference in body at {prefix}: {annotation!r}")
    if origin is typing.Annotated:
        return uuid_body_fields(args[0], prefix, _seen)
    if origin is typing.Literal:
        return []
    if origin is dict or annotation is dict:
        key_t, value_t = (tuple(args) + (Any, Any))[:2]
        return sorted(set(
            uuid_body_fields(key_t, f"{prefix}.keys", _seen)
            + uuid_body_fields(value_t, f"{prefix}.values", _seen)
        ))
    if origin is not None:  # Union / list / set / tuple / Sequence / ...
        out: list[str] = []
        for arg in args:
            if arg is Ellipsis:
                continue
            out.extend(uuid_body_fields(arg, prefix, _seen))
        return sorted(set(out))
    if inspect.isclass(annotation) and issubclass(annotation, BaseModel):
        if annotation in _seen:
            return []  # a cycle; its fields were enumerated on this path
        out = []
        for name, info in annotation.model_fields.items():
            out.extend(uuid_body_fields(info.annotation, f"{prefix}.{name}", _seen | {annotation}))
        return sorted(set(out))
    if annotation in (list, set, tuple, frozenset, object, Any, AwareDatetime, NaiveDatetime):
        return []
    from starlette.datastructures import UploadFile

    if inspect.isclass(annotation) and issubclass(annotation, UploadFile):
        return []  # an uploaded file carries no typed id field
    if inspect.isclass(annotation) and (
        issubclass(annotation, (str, int, float, bool, bytes))
        or annotation.__module__ in ("datetime", "decimal", "enum")
        or issubclass(annotation, __import__("enum").Enum)
    ):
        return []
    raise ContractError(f"opaque body annotation at {prefix}: {annotation!r}")


def route_body_uuid_fields(route: APIRoute) -> list[str]:
    """Parameter paths (``body.target_id``) of every UUID in the route's body."""
    fields: list[str] = []
    for param in route.dependant.body_params:
        fields.extend(uuid_body_fields(param.field_info.annotation, param.name))
    return sorted(set(fields))
