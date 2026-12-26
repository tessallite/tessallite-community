"""Mutation-sensitive inventory for the G3 join-population consumers.

This is intentionally an explicit inventory, not a claim that AST inspection
can prove arbitrary future Python.  The guard catches the practical failure
mode for this change: a known builder, wrapper, alias, or re-export is changed
back to projection-only logic without being wired to the shared contract.  A
new builder-shaped function or a new import alias must be added to the
inventory before the guard passes.

The check is deliberately about AST calls and value flow, rather than text.
That distinction matters: a dead reference to ``augment_required_table_ids``
or a call whose result is discarded is not a serving contract.  Unknown import
forms and parse failures are violations. A production module reaches a listed
module only through a classified import statement. Any string literal that
names a listed module, alone or followed by ``:`` or ``.`` and an object name
(as a literal dynamic import or a qualified-name lookup such as
``pkgutil.resolve_name`` must), matched on whole module-name components, and
any attribute access to one through a package object are violations, whatever
performs the import. The guarantee is static: module names computed at run
time and arbitrary Python control flow are outside it.
"""
from __future__ import annotations

import ast
import os
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Iterator, Mapping


class _Use(Enum):
    """What the transformed value must still reach in this consumer."""

    VALUE = auto()
    SQL = auto()
    JOIN_CHOICE = auto()
    IMPACT_SCOPE = auto()
    PLAN_FILTER = auto()
    REFRESH_PLAN = auto()
    FINGERPRINT_PLAN = auto()
    FINGERPRINT_DEFINING = auto()
    FINGERPRINT = auto()
    ADMISSION = auto()
    RETAIN_TABLES = auto()
    CHECK_RETAINED = auto()
    REFUSAL = auto()


@dataclass(frozen=True)
class ConsumerSpec:
    path: str
    function: str
    required_symbols: tuple[str, ...]
    note: str
    obligation: _Use = _Use.VALUE


_CONSTANTS = frozenset({"NQ_POPULATION_CONTRACT_VERSION", "NQ_CANONICAL_FORCE_ROUTE"})


# Keep this list exhaustive for the production routes that can choose a FROM
# graph.  Functions which delegate to a wired helper name the delegate in
# ``required_symbols``; the guard does not pretend to follow arbitrary calls.
CONSUMER_INVENTORY: tuple[ConsumerSpec, ...] = (
    ConsumerSpec(
        "services/query-router/src/rewrite/table_resolution.py",
        "_resolve_required_and_base_tables",
        ("augment_required_table_ids",),
        "source semantic table closure",
    ),
    ConsumerSpec(
        "services/query-router/src/rewrite/source_sql.py",
        "_build_no_columns_sql",
        ("_population_from_clause",),
        "source COUNT/constant population consumes the joined FROM clause",
    ),
    ConsumerSpec(
        "services/query-router/src/rewrite/source_sql.py",
        "_population_from_clause",
        ("_bind_no_column_source_graph",),
        "source COUNT/constant population delegates to its graph binder",
    ),
    ConsumerSpec(
        "services/query-router/src/rewrite/source_graph.py",
        "_bind_no_column_source_graph",
        ("augment_required_table_ids",),
        "source COUNT/constant population",
    ),
    ConsumerSpec(
        "services/query-router/src/rewrite/source_sql.py",
        "_build_source_sql",
        ("_bind_source_dependency_graph",),
        "source projected route delegates to its graph binder",
    ),
    ConsumerSpec(
        "services/query-router/src/rewrite/source_graph.py",
        "_bind_source_dependency_graph",
        ("_resolve_required_and_base_tables",),
        "source projected route delegates to table resolution",
    ),
    ConsumerSpec(
        "services/query-router/src/semantic/fact_group_population.py",
        "source_population_plan",
        ("plan_join_tree",),
        "fact-group source population plan (checked against every population edge)",
    ),
    ConsumerSpec(
        "shared/semantic/join_planner.py",
        "plan_join_tree",
        ("population_defining_join_rows",),
        "saved relationship paths retain every population-defining edge of a parallel pair",
    ),
    ConsumerSpec(
        "services/query-router/src/rewrite/model_relation.py",
        "substitute_model_relation",
        ("rewrite_for_raw", "_build_no_columns_sql"),
        "model relation delegates its FROM graph to the raw route; it reads the "
        "closure only to decide whether the base table alone is the model",
    ),
    ConsumerSpec(
        "services/query-router/src/rewrite/source_sql.py",
        "_build_persona_star_sql",
        ("augment_required_table_ids",),
        "persona/CLS star population closure",
    ),
    ConsumerSpec(
        "services/query-router/src/rewrite/source_sql.py",
        "_population_star_from_clause",
        ("augment_required_table_ids",),
        "unrestricted model star population closure",
    ),
    ConsumerSpec(
        "services/query-router/src/rewrite/source_sql.py",
        "_substitute_table_names",
        ("_population_star_from_clause",),
        "unrestricted model star passes its closure to the FROM builder",
    ),
    ConsumerSpec(
        "services/query-router/src/rewrite/raw_sql.py",
        "rewrite_for_raw",
        ("augment_required_table_ids",),
        "raw source route passes the population closure to the shared FROM builder",
    ),
    ConsumerSpec(
        "services/model-service/src/api/_artifact_reuse.py",
        "_publication_closure",
        ("augment_required_table_ids",),
        "publication reuse includes population dependencies in the plan bound",
    ),
    ConsumerSpec(
        "shared/model_change_impact.py",
        "model_change_impact",
        ("population_defining_join_rows",),
        "publication impact reads the served population-defining edges to find "
        "workload whose row population a deploy changed; it builds no FROM graph",
        obligation=_Use.IMPACT_SCOPE,
    ),
    ConsumerSpec(
        "services/optimizer/src/lifecycle/creator.py",
        "_create_aggregate_impl",
        ("compile_aggregate_model_query",),
        "optimizer aggregate creation uses the governed model compiler",
    ),
    ConsumerSpec(
        "services/optimizer/src/lifecycle/creator.py",
        "_narrow_effective_measures_to_query_population",
        ("aggregate_plan_upper_bound", "population_defining_table_ids"),
        "optimizer candidate population bound",
        obligation=_Use.PLAN_FILTER,
    ),
    ConsumerSpec(
        "shared/semantic/aggregate_refresh_population.py",
        "compute_aggregate_population_plan",
        ("aggregate_plan_upper_bound", "population_defining_table_ids"),
        "C6.3-S2 create/refresh population fingerprint",
        obligation=_Use.REFRESH_PLAN,
    ),
    ConsumerSpec(
        "services/scheduler/src/jobs/full_refresh.py",
        "_full_refresh_aggregate_locked",
        ("compute_aggregate_population_plan", "refuse_refresh_for_population_plan", "compile_aggregate_model_query"),
        "scheduler full refresh checks population parity and uses the governed compiler",
    ),
    ConsumerSpec(
        "services/scheduler/src/jobs/incremental_refresh.py",
        "_incremental_refresh_aggregate_locked",
        ("compute_aggregate_population_plan", "refuse_refresh_for_population_plan", "compile_aggregate_model_query"),
        "scheduler incremental refresh checks population parity and uses the governed compiler",
    ),
    ConsumerSpec(
        "services/scheduler/src/jobs/full_refresh.py",
        "full_refresh_aggregate",
        ("_full_refresh_aggregate_locked",),
        "scheduler full materialization wrapper",
    ),
    ConsumerSpec(
        "services/scheduler/src/jobs/incremental_refresh.py",
        "incremental_refresh_aggregate",
        ("_incremental_refresh_aggregate_locked",),
        "scheduler incremental materialization wrapper",
    ),
    ConsumerSpec(
        "services/query-router/src/routing/aggregate_population.py",
        "aggregate_population_proven",
        ("population_defining_table_ids",),
        "aggregate candidate/admission proof",
        obligation=_Use.ADMISSION,
    ),
    ConsumerSpec(
        "services/query-router/src/routing/pocket_population.py",
        "population_proven",
        ("population_defining_table_ids",),
        "pocket build/proof contract",
        obligation=_Use.RETAIN_TABLES,
    ),
    ConsumerSpec(
        "services/query-router/src/routing/pocket_matcher.py",
        "_edges_from_rows",
        ("JoinEdge", "normalized_population_participation"),
        "snapshot/live graph loader carries the normalized participation field",
    ),
    ConsumerSpec(
        "services/query-router/src/rewrite/joins.py",
        "_build_joined_from_clause",
        ("plan_join_tree",),
        "source renderer consumes the table-resolution closure",
    ),
    ConsumerSpec(
        "services/query-router/src/routing/aggregate_matcher.py",
        "_population_proven_for",
        ("_population.proven",),
        "aggregate admission wrapper",
    ),
    ConsumerSpec(
        "shared/named_query/population_contract.py",
        "named_query_population_fingerprint",
        ("NQ_POPULATION_CONTRACT_VERSION",),
        "NQ artifact contract fingerprint",
    ),
    ConsumerSpec(
        "shared/named_query/refresh.py",
        "_get_rewritten_sql",
        ("compile_named_query_sql",),
        "NQ refresh delegates to the canonical source compiler",
    ),
    ConsumerSpec(
        "shared/named_query/compilation.py",
        "compile_named_query_sql",
        ("NQ_CANONICAL_FORCE_ROUTE", "explain_source_query"),
        "canonical Named Query envelope reaches the shared governed transport",
    ),
    ConsumerSpec(
        "shared/governed_router.py",
        "explain_source_query",
        ("client.post",),
        "shared transport consumes the caller's canonical body and proves the source route",
    ),
    ConsumerSpec(
        "shared/semantic/aggregate_model_query.py",
        "compile_aggregate_model_query",
        ("_compile_build_query",),
        "aggregate build uses the router-backed model compile",
    ),
    ConsumerSpec(
        "shared/semantic/aggregate_model_query.py",
        "_compile_build_query",
        ("compile_named_query_sql",),
        "aggregate build reuses the Named Query canonical source compiler",
    ),
    ConsumerSpec(
        "services/query-router/src/routing/named_query_generation_guard.py",
        "assert_named_query_route_admissible",
        ("named_query_population_manifest_matches",),
        "NQ serve admission wrapper",
    ),
    ConsumerSpec(
        "services/query-router/src/api/query_explain.py",
        "_handle_explain",
        # Bug-10721 / Bug-12548: explain binds on the persona surface through
        # the preparation it shares with execution
        # (api.governed_query._prepare_governed_query -> _prepare_governed_stages
        # -> security.persona_gate.bind_query_with_persona_surface).
        ("_owner_api_governed_query._prepare_governed_query",),
        "explain consumer of the ordinary source/aggregate/pocket router",
    ),

    ConsumerSpec(
        "shared/pocket/refresh.py",
        "_get_rewritten_sql",
        ("explain_source_query",),
        "pocket refresh body delegates to the governed transport",
    ),
)

DISCOVERY_NAME_FRAGMENTS = (
    "compile_aggregate_model_query",
    "compile_named_query_sql",
    "explain_source_query",
    "_build_joined_from_clause",
    "rewrite_for_raw",
    "_build_no_columns_sql",
    "_population_star_from_clause",
    "population_proven",
    "full_refresh_aggregate",
    "incremental_refresh_aggregate",
    "_get_rewritten_sql",
    "_compile_build_query",
    "_handle_explain",
)

_EXCLUDED_PARTS = frozenset({
    ".git", ".venv", "venv", "site-packages", "__pycache__",
})


def _root() -> Path:
    return Path(__file__).resolve().parents[2]


def _function_nodes(tree: ast.AST) -> dict[str, ast.AST]:
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _qualified_name(node: ast.AST) -> str | None:
    """Return a static dotted name, or ``None`` for dynamic syntax."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _qualified_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else None
    return None


_POPULATION_MODULE = "shared.semantic.join_population_serving"
_CONTRACT_MODULES = {
    "shared.semantic.aggregate_model_query": {"compile_aggregate_model_query"},
    "shared.named_query.compilation": {"compile_named_query_sql"},
    _POPULATION_MODULE: {
        "augment_required_table_ids",
        "population_defining_join_rows",
        "population_defining_table_ids",
        "normalized_population_participation",
    },
}
_CONTRACT_MODULE_NAMES = {module.rsplit(".", 1)[-1] for module in _CONTRACT_MODULES}
_CONTRACT_PACKAGES = {"shared", "shared.semantic", "shared.named_query"}
_CONTRACT_CALL_OWNERS = {
    symbol: module for module, symbols in _CONTRACT_MODULES.items() for symbol in symbols
}
_CONTRACT_MODULE_SUFFIXES = frozenset(
    ".".join(parts[index:])
    for parts in (module.split(".") for module in _CONTRACT_MODULES)
    for index in range(len(parts))
)
# The guard names the contract modules in its own tables; it imports none.
_GUARD_MODULE = "shared/semantic/join_population_coverage.py"


def _names_contract_module(text: str) -> bool:
    """Whether a string names a contract module, alone or with an object after it.

    The name is matched on whole dotted components from its start, after any
    relative leading dots, so a longer module name or prose that only contains
    one never matches. What follows the module, after ``:`` or ``.``, must be an
    object name or nothing: ``pkgutil.resolve_name`` accepts both separators,
    and an empty remainder is the literal part of a formatted string.
    """
    parts = text.lstrip(".").replace(":", ".", 1).split(".")
    for end in range(1, len(parts) + 1):
        if ".".join(parts[:end]) in _CONTRACT_MODULE_SUFFIXES:
            rest = parts[end:]
            return rest in ([], [""]) or all(part.isidentifier() for part in rest)
    return False


def _absolute_module(module: str, level: int, path: str) -> str:
    if not level:
        return module
    package = path.split("/")[:-1]
    if package[:1] == ["services"]:
        package = package[2:]  # Each service imports from its own src package.
    if level > len(package):
        return ""
    base = ".".join(package[:len(package) - level + 1])
    return f"{base}.{module}" if module else base


def _import_aliases(tree: ast.AST, path: str) -> tuple[dict[str, str], list[str]]:
    """Identify static contract imports and report every other way to reach one.

    A dynamic import or a qualified-name lookup has to carry the contract
    module's name, or its part below a package, in a string, alone or followed
    by an object name; reaching it through a package object has to load it as
    an attribute. Both are reported whichever callable, alias, wildcard or
    wrapper performs the import, so the classification does not depend on
    recognising the import machinery. Only a classified import statement binds
    a contract module.
    """
    aliases: dict[str, str] = {}
    unknown: set[str] = set()
    attribute_loads: list[ast.Attribute] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _absolute_module(node.module or "", node.level, path)
            for imported in node.names:
                local = imported.asname or imported.name
                qualified = f"{module}.{imported.name}"
                if imported.name == "*" and (module in _CONTRACT_MODULES or module in _CONTRACT_PACKAGES):
                    unknown.add(f"{module}: star import")
                elif qualified in _CONTRACT_MODULES:
                    aliases[local] = qualified
                elif module in _CONTRACT_MODULES:
                    if module == _POPULATION_MODULE or imported.name in _CONTRACT_MODULES[module]:
                        aliases[local] = qualified
                elif module in _CONTRACT_PACKAGES and imported.name in _CONTRACT_MODULE_NAMES:
                    unknown.add(f"{qualified}: unclassified contract module")
        elif isinstance(node, ast.Import):
            for imported in node.names:
                if imported.name in _CONTRACT_MODULES:
                    aliases[imported.asname or imported.name] = imported.name
        elif isinstance(node, ast.Attribute) and node.attr in _CONTRACT_MODULE_NAMES:
            attribute_loads.append(node)
        elif (
            isinstance(node, ast.Constant) and isinstance(node.value, str)
            and path != _GUARD_MODULE and _names_contract_module(node.value)
        ):
            unknown.add(f"{node.value!r}: contract module named by a string (dynamic import)")

    # An attribute named after a contract module reaches it through a package
    # object (imported statically or dynamically) unless the attribute chain is
    # itself the classified import, as after ``import shared.semantic.<module>``.
    for node in attribute_loads:
        raw = _qualified_name(node)
        if raw not in aliases:
            unknown.add(f"{raw or ast.unparse(node)}: contract access through a package object")
    return aliases, sorted(unknown)


def _resolve_name(raw: str, aliases: Mapping[str, str]) -> str:
    prefix = raw
    while prefix:
        if prefix in aliases:
            return aliases[prefix] + raw[len(prefix):]
        prefix = prefix.rpartition(".")[0]
    return raw


def _resolved_call_name(call: ast.Call, aliases: Mapping[str, str]) -> str | None:
    raw = _qualified_name(call.func)
    if raw is None:
        return None
    resolved = _resolve_name(raw, aliases)
    module, _, symbol = resolved.rpartition(".")
    if symbol in _CONTRACT_CALL_OWNERS:
        return symbol if module == _CONTRACT_CALL_OWNERS[symbol] else None
    return resolved


def _parent_map(node: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(node):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _target_names(node: ast.AST) -> set[str]:
    return {
        child.id
        for child in ast.walk(node)
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
    }


def _store_owner(node: ast.Name, parents: Mapping[ast.AST, ast.AST]) -> ast.AST | None:
    parent = parents.get(node)
    while isinstance(parent, (ast.Tuple, ast.List, ast.Starred)):
        parent = parents.get(parent)
    return parent


_VALIDATION_CALLS = frozenset({
    "all", "any", "isdisjoint", "issubset", "issuperset", "matches", "validate",
})

# Only these explicit serving/render calls prove that the contract value has
# reached a consumer.  Generic observations (``tuple(value)``, ``set(value)``,
# logging, metrics, and arbitrary helper calls) are intentionally excluded.
# The transformation entries are the small, governed graph operations whose
# result is subsequently consumed by one of the serving calls.
_SEMANTIC_SINK_CALLS = frozenset({
    "_build_joined_from_clause",
    "_resolve_required_and_base_tables",
    "plan_join_tree",
    "postgres_ddl.build_pg_ctas",
    "build_pg_ctas",
    "_transpile_ddl",
    "population_proven",
    "aggregate_population_proven",
    "route_query",
    # Routes a governed preparation through ``route_query`` (governed_query).
    "_route_prepared_query",
    "_from_text",
    "parse_one",
    "refuse_refresh_for_population_plan",
    "explain_source_query",
    "_stable_hash",
})
# Named result tuples that only hand a graph back to an inventoried caller.
_RESULT_CARRIERS = frozenset({"_SourceGraph"})
# Only the governed explain response's SQL field is a serving value. Reading
# route metadata or population evidence alone must not prove this consumer.
_RESULT_SUBSCRIPT_KEYS = {
    ("shared/named_query/refresh.py", "_get_rewritten_sql", "compile_named_query_sql"):
        frozenset({"rewritten_query"}),
    ("shared/semantic/aggregate_model_query.py", "compile_aggregate_model_query", "_compile_build_query"):
        frozenset({"rewritten_query"}),
    ("shared/pocket/refresh.py", "_get_rewritten_sql", "explain_source_query"):
        frozenset({"rewritten_query"}),
}
_SEMANTIC_TRANSFORM_CALLS = frozenset({
    "aggregate_plan_upper_bound",
    "population_defining_join_rows",
    "population_defining_table_ids",
    # The compiler returns a structured SQL artifact. Its governed use is the
    # artifact's SQL/output metadata reaching the materialisation plan, not a
    # second FROM-builder call in the caller.
    "compile_aggregate_model_query",
})

# Pure operations carry the value onward. Even a known plan builder must
# produce a result that is subsequently used.
_GOVERNED_VALUE_CALLS = _SEMANTIC_TRANSFORM_CALLS | _RESULT_CARRIERS | {
    "set", "frozenset", "sorted", "all", "any",
    "_reachable_from", "_attaches_losslessly",
    "AggregatePopulationPlan",
    "postgres_ddl.build_pg_ctas", "postgres_ddl.build_pg_ctas_into",
    "postgres_ddl.build_pg_select_and_create", "MaterializationPlan",
    "render_materialization_plan", "translate_canonical",
}
_GOVERNED_EFFECTS = {
    "execute_materialization_statements", "execute_source_ddl", "stream_to_staging_table",
}

# The refresh population fingerprint hashes the bounded plan and the mandatory
# population set, each through its own argument; its result must reach the
# returned plan's ``fingerprint`` field.
_FINGERPRINT_ARGUMENTS = {
    _Use.FINGERPRINT_PLAN: "plan_table_ids",
    _Use.FINGERPRINT_DEFINING: "population_defining_table_ids",
}
_REFRESH_FINGERPRINT_INPUTS = {
    "aggregate_plan_upper_bound": _Use.FINGERPRINT_PLAN,
    "population_defining_table_ids": _Use.FINGERPRINT_DEFINING,
}

_CLOSURE_TUPLE_CALLS = frozenset({"_bind_no_column_source_graph", "_bind_source_dependency_graph"})
_REFUSAL_CALLS = frozenset({
    "named_query_population_manifest_matches", "refuse_refresh_for_population_plan",
})


def _node_position(node: ast.AST) -> tuple[int, int]:
    return (getattr(node, "lineno", -1), getattr(node, "col_offset", -1))


def _is_validation_only_use(
    load: ast.Name,
    parents: Mapping[ast.AST, ast.AST],
) -> bool:
    """Exclude ordered uses which only validate a contract result."""
    parent = parents.get(load)
    if isinstance(parent, ast.Call):
        raw_name = _qualified_name(parent.func)
        terminal = raw_name.rsplit(".", 1)[-1] if raw_name else None
        if terminal in (_SEMANTIC_SINK_CALLS | _SEMANTIC_TRANSFORM_CALLS):
            return False
    if isinstance(parent, ast.Compare):
        return True
    if isinstance(parent, ast.Attribute):
        call = parents.get(parent)
        if isinstance(call, ast.Call) and call.func is parent:
            return getattr(parent, "attr", "") in _VALIDATION_CALLS
    current: ast.AST | None = load
    while current is not None:
        parent = parents.get(current)
        if isinstance(parent, (ast.If, ast.While)) and parent.test is current:
            return True
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            break
        current = parent
    return False


def _is_semantic_sink(
    load: ast.Name,
    parents: Mapping[ast.AST, ast.AST],
) -> bool:
    """Return whether an ordered use feeds a serving/render plan sink.

    A generic call or container construction is not evidence of serving: it
    may merely observe the value before a later overwrite.  Only the explicit
    serving calls and governed graph transformations below qualify.
    """
    if _is_validation_only_use(load, parents):
        return False
    parent = parents.get(load)
    if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
        return False  # alias propagation is followed by the caller
    if isinstance(parent, ast.Return):
        return True
    current: ast.AST | None = parent
    while isinstance(current, (ast.Tuple, ast.List, ast.Set, ast.Dict)):
        current = parents.get(current)
    if isinstance(current, ast.Return):
        return True
    # A named result tuple returned to the caller is the same as returning a
    # tuple; the caller's own inventory entry proves the value reaches a sink.
    carrier = current
    if isinstance(carrier, ast.keyword):
        carrier = parents.get(carrier)
    if (
        isinstance(carrier, ast.Call)
        and isinstance(parents.get(carrier), ast.Return)
    ):
        carrier_name = _qualified_name(carrier.func)
        if carrier_name in _RESULT_CARRIERS or (
            carrier_name == "CompiledAggregateModelQuery"
            and isinstance(current, ast.keyword) and current.arg == "sql"
        ) or (
            carrier_name == "_PopulationSourceGraph"
            and isinstance(current, ast.keyword) and current.arg == "required_table_ids"
        ):
            return True
    call: ast.Call | None = None
    if isinstance(current, ast.Call):
        call = current
    elif isinstance(current, ast.keyword):
        candidate = parents.get(current)
        if isinstance(candidate, ast.Call):
            call = candidate
    if call is None or _is_discarded(call, parents):
        return False
    raw_name = _qualified_name(call.func)
    terminal = raw_name.rsplit(".", 1)[-1] if raw_name else None
    return terminal in (_SEMANTIC_SINK_CALLS | _SEMANTIC_TRANSFORM_CALLS)


def _is_discarded(node: ast.AST, parents: Mapping[ast.AST, ast.AST]) -> bool:
    """Whether ``node``'s value, however deeply nested, ends in an expression statement.

    A named expression keeps the value and a yield hands it to the caller, so
    neither is a discard even when it stands as its own statement.
    """
    owner = parents.get(node)
    while owner is not None and not isinstance(owner, (ast.stmt, ast.NamedExpr, ast.Yield, ast.YieldFrom)):
        owner = parents.get(owner)
    return isinstance(owner, ast.Expr)


def _ordered_value_reaches_sink(
    function_node: ast.AST,
    parents: Mapping[ast.AST, ast.AST],
    name: str,
    after: tuple[int, int],
    *,
    seen: set[tuple[str, tuple[int, int]]],
    subscript_keys: frozenset[str] = frozenset(),
    definition: ast.AST | None = None,
    result_of: str = "",
) -> bool:
    """Follow one enumerated value until a sink or an ordered reassignment."""
    if not name or (name, after) in seen:
        return False
    seen.add((name, after))
    events = sorted(
        (
            child for child in _walk_function(function_node)
            if isinstance(child, ast.Name)
            and child.id == name
            and _node_position(child) > after
        ),
        key=_node_position,
    )
    for event in events:
        parent = parents.get(event)
        if definition is not None and _opposite_if_arms(event, definition, parents):
            continue
        if isinstance(event.ctx, (ast.Store, ast.Del)):
            parent = _store_owner(event, parents)
            # The target store belonging to the alias assignment is the
            # propagation edge itself.  Skip it; a later store is a genuine
            # overwrite and must still kill the proof.
            if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                if isinstance(parent, ast.AugAssign):
                    continue
                # The original assignment target and a later simple alias
                # target are propagation edges. A value-producing call or a
                # literal has no source Name and therefore remains a kill.
                value = getattr(parent, "value", None)
                if _node_position(parent) == after or (
                    isinstance(value, ast.Name) and value.id == name
                ):
                    continue
                if isinstance(value, ast.Call):
                    value_name = _qualified_name(value.func)
                    value_terminal = value_name.rsplit(".", 1)[-1] if value_name else None
                    if value_terminal in (_SEMANTIC_TRANSFORM_CALLS | {"augment_required_table_ids"}) and any(
                        isinstance(arg, ast.Name) and arg.id == name
                        for arg in ast.walk(value)
                    ):
                        targets = _target_names(parent)
                        return any(
                            _ordered_value_has_governed_use(
                                function_node,
                                parents,
                                target,
                                parent,
                                seen=set(),
                            )
                            for target in targets
                        )
            return False  # the contract value was killed before consumption
        if result_of in _REFUSAL_CALLS and _controls_refusal(event, parents):
            return True
        if result_of in _CLOSURE_TUPLE_CALLS and isinstance(parent, ast.keyword):
            if parent.arg != "required_table_ids":
                continue
        if result_of == "_population_star_from_clause" and isinstance(parent, ast.Attribute):
            argument = parents.get(parent)
            builder = parents.get(argument)
            if (
                parent.attr == "required_table_ids" and isinstance(argument, ast.keyword)
                and argument.arg == "required_table_ids" and isinstance(builder, ast.Call)
                and _qualified_name(builder.func) == "_build_joined_from_clause"
            ):
                return True
        if result_of == "plan_join_tree" and isinstance(parent, ast.For) and parent.iter is event:
            loop_names = _target_names(parent.target)
            if any(
                isinstance(call, ast.Call) and _qualified_name(call.func) == "_join_step"
                and any(isinstance(arg, ast.Name) and arg.id in loop_names for arg in ast.walk(call))
                for statement in parent.body for call in ast.walk(statement)
            ):
                return True
        if result_of == "client.post" and isinstance(parent, ast.Attribute) and parent.attr == "json":
            use = parents.get(parent)
            assignment = parents.get(use)
            if isinstance(use, ast.Call) and isinstance(assignment, ast.Assign) and any(
                _ordered_value_reaches_sink(
                    function_node, parents, target, _node_position(assignment), seen=seen,
                )
                for target in _target_names(assignment)
            ):
                return True
        if _is_validation_only_use(event, parents):
            continue
        field_read = None
        key = None
        if isinstance(parent, ast.Subscript) and parent.value is event:
            field_read, key = parent, parent.slice
        elif isinstance(parent, ast.Attribute) and parent.value is event and parent.attr == "get":
            call = parents.get(parent)
            if isinstance(call, ast.Call) and call.func is parent and len(call.args) == 1 and not call.keywords:
                field_read, key = call, call.args[0]
        if field_read is not None:
            # A response field reaches the caller only when its exact contract
            # key is returned or its assigned alias later reaches a sink.
            if isinstance(key, ast.Constant) and key.value in subscript_keys:
                enclosing = parents.get(field_read)
                if isinstance(enclosing, ast.Return):
                    return True
                if isinstance(enclosing, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                    return any(
                        _ordered_value_reaches_sink(
                            function_node, parents, target, _node_position(enclosing),
                            seen=seen,
                        )
                        for target in _target_names(enclosing)
                    )
            continue
        if subscript_keys and not isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            continue  # A response envelope cannot substitute for its SQL field.
        if isinstance(parent, ast.Call):
            # ``set(contract_value)`` is the bounded representation change used
            # by the shared FROM builder before it passes the closure to the
            # join planner. A discarded ``tuple(contract_value)`` remains a
            # non-sink observation and is intentionally not accepted here.
            raw_name = _qualified_name(parent.func)
            terminal = raw_name.rsplit(".", 1)[-1] if raw_name else None
            if terminal in {"set", "frozenset"}:
                assignment = parents.get(parent)
                while isinstance(assignment, (ast.IfExp, ast.BoolOp, ast.UnaryOp)):
                    assignment = parents.get(assignment)
                if isinstance(assignment, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                    targets = _target_names(assignment)
                    return any(
                        _ordered_value_reaches_sink(
                            function_node,
                            parents,
                            target,
                            _node_position(assignment),
                            seen=seen,
                            subscript_keys=subscript_keys,
                        )
                        for target in targets
                    )
        if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            targets = _target_names(parent)
            if any(
                _ordered_value_reaches_sink(
                    function_node, parents, target, _node_position(parent), seen=seen,
                    subscript_keys=subscript_keys, result_of=result_of,
                )
                for target in targets
            ):
                return True
            continue
        # A value can pass through a bounded expression used to derive the
        # next serving-plan variable (set algebra in the raw route, for
        # example).  Follow only expression nodes into an assignment; a Call
        # is deliberately excluded so ``tuple(value)`` remains a vacuous
        # observation rather than a propagation edge.
        current: ast.AST | None = parent
        while isinstance(current, (
            ast.BinOp, ast.BoolOp, ast.UnaryOp, ast.IfExp, ast.Compare,
            ast.Set, ast.List, ast.Tuple, ast.Dict, ast.SetComp, ast.ListComp,
            ast.DictComp, ast.GeneratorExp, ast.Starred, ast.FormattedValue,
            ast.JoinedStr,
        )):
            current = parents.get(current)
        if isinstance(current, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = _target_names(current)
            if targets:
                return any(
                    _ordered_value_reaches_sink(
                        function_node, parents, target, _node_position(current), seen=seen,
                        subscript_keys=subscript_keys,
                    )
                    for target in targets
                )
            return False
        if isinstance(parent, ast.IfExp) and parent.test is not event and isinstance(current, ast.Return):
            return True
        # A non-sink observation (including tuple/list constructors) is not
        # proof by itself, but it also does not terminate the value's ordered
        # def-use walk.  Continue looking for the genuine serving sink; any
        # intervening Store above has already killed the proof.
        if _is_semantic_sink(event, parents):
            return True
    return False


def _opposite_if_arms(node: ast.AST, definition: ast.AST, parents: Mapping[ast.AST, ast.AST]) -> bool:
    """A write in the other arm cannot replace the value on this path."""
    def arms(child):
        result = {}
        while (parent := parents.get(child)) is not None:
            if isinstance(parent, ast.If) and child is not parent.test:
                result[parent] = child in parent.body
            child = parent
        return result

    origin = arms(definition)
    return any(branch in origin and origin[branch] != arm for branch, arm in arms(node).items())


def _controls_refusal(
    node: ast.AST, parents: Mapping[ast.AST, ast.AST], *, allow_continue: bool = False,
) -> bool:
    parent = parents.get(node)
    if isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.Not):
        node, parent = parent, parents.get(parent)
    exits = (ast.Return, ast.Raise, ast.Continue) if allow_continue else (ast.Return, ast.Raise)
    return isinstance(parent, ast.If) and parent.test is node and any(
        isinstance(statement, exits) for statement in parent.body
    )


def _call_has_result_flow(
    call: ast.Call,
    function_node: ast.AST,
    parents: Mapping[ast.AST, ast.AST],
    symbol: str,
    *,
    obligation: _Use,
    subscript_keys: frozenset[str] = frozenset(),
) -> bool:
    """Whether a contract call reaches a consumer-visible value.

    An assignment is accepted only when the assigned value is subsequently
    loaded.  This rejects both a bare/dead call and a discarded-result
    mutation.  Predicate calls (manifest matching) and constructor-field calls
    are accepted when their enclosing expression consumes them.
    """
    parent = parents.get(call)
    while isinstance(parent, (ast.Await, ast.Yield, ast.YieldFrom)):
        parent = parents.get(parent)
    if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
        if symbol in _CLOSURE_TUPLE_CALLS:
            # The graph binders return several values. The fifth member is
            # the resolved table closure, which must reach the FROM builder.
            target = parent.targets[0] if isinstance(parent, ast.Assign) else parent.target
            if not isinstance(target, ast.Tuple) or len(target.elts) != 7:
                return False
            target_names = _target_names(target.elts[4])
        else:
            target_names = _binding_target_names(parent)
        if symbol == "_owner_api_governed_query._prepare_governed_query":
            # A valid historical route cannot vouch for the fallback or ordinary route.
            routes = [
                child for child in _walk_function(function_node)
                if isinstance(child, ast.Call)
                and _qualified_name(child.func) == "_owner_api_governed_query._route_prepared_query"
            ]
            if not routes:
                return False
            for route in routes:
                argument = route.args[0] if route.args else next(
                    (kw.value for kw in route.keywords if kw.arg == "preparation"), None,
                )
                if not _uses_original_input(function_node, route, argument, target_names, after=_node_position(call)):
                    return False
        if symbol in _SEMANTIC_TRANSFORM_CALLS:
            if symbol == "compile_aggregate_model_query":
                obligation = _Use.SQL
            elif symbol == "population_defining_join_rows" and obligation is _Use.VALUE:
                obligation = _Use.JOIN_CHOICE
            needs_bound = symbol == "population_defining_table_ids" and obligation in {
                _Use.ADMISSION, _Use.PLAN_FILTER, _Use.REFRESH_PLAN,
            }
            uses = [(obligation, needs_bound)]
            if obligation is _Use.REFRESH_PLAN:
                # Creation and refresh decide on the persisted fingerprint, not
                # on the returned table set, so the same value must also be
                # the fingerprint's own input. Each obligation holds separately.
                uses.append((_REFRESH_FINGERPRINT_INPUTS[symbol], False))
            return all(
                any(
                    _ordered_value_has_governed_use(
                        function_node, parents, target, parent, seen=set(),
                        needs_bound=bound, obligation=use,
                    )
                    for target in target_names
                )
                for use, bound in uses
            )
        return any(
            _ordered_value_reaches_sink(
                function_node,
                parents,
                target,
                _node_position(parent),
                seen=set(),
                subscript_keys=subscript_keys,
                definition=parent,
                result_of=symbol,
            )
            for target in target_names
        )
    if obligation is not _Use.VALUE:
        return False  # A direct return cannot discharge a specific plan obligation.
    if symbol in _REFUSAL_CALLS:
        return _controls_refusal(call, parents)
    if symbol == "JoinEdge":
        return isinstance(parent, ast.Call) and _qualified_name(parent.func) == "edges.append"
    if symbol == "normalized_population_participation":
        constructor = parents.get(parent)
        return (
            isinstance(parent, ast.keyword) and parent.arg == "population_participation"
            and isinstance(constructor, ast.Call) and _qualified_name(constructor.func) == "JoinEdge"
        )
    return isinstance(parent, ast.Return) and not subscript_keys


def _binding_position(binding: ast.AST) -> tuple[int, int]:
    """A binding takes effect after its value (or loop iterable) is read."""
    value = binding.iter if isinstance(binding, (ast.For, ast.AsyncFor)) else binding.value
    return value.end_lineno, value.end_col_offset


def _binding_target_names(binding: ast.AST) -> set[str]:
    targets = binding.targets if isinstance(binding, ast.Assign) else [binding.target]
    return {name for target in targets for name in _target_names(target)}


def _unions_with_kept(owner: ast.AST, value: ast.AST) -> bool:
    if not isinstance(owner, ast.BinOp) or not isinstance(owner.op, ast.BitOr):
        return False
    other = owner.right if owner.left is value else owner.left
    while (
        isinstance(other, ast.Call) and _qualified_name(other.func) in {"set", "frozenset"}
        and len(other.args) == 1
    ):
        other = other.args[0]
    return isinstance(other, ast.Name) and other.id == "kept"


def _checks_candidate_plan(value: ast.AST, parents: Mapping[ast.AST, ast.AST]) -> bool:
    method = parents.get(value)
    if not isinstance(method, ast.Attribute) or _qualified_name(method) != "kept.issubset":
        return False
    check = parents.get(method)
    if not isinstance(check, ast.Call) or check.func is not method or len(check.args) != 1:
        return False
    negative = parents.get(check)
    if _qualified_name(check.args[0]) != "plan" or not isinstance(negative, ast.UnaryOp):
        return False
    branch = parents.get(negative)
    return (
        isinstance(negative.op, ast.Not) and isinstance(branch, ast.If) and branch.test is negative
        and any(
            isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Constant) and stmt.value.value is False
            for stmt in branch.body
        )
    )


def _governed_value_uses(
    load: ast.Name,
    parents: Mapping[ast.AST, ast.AST],
    *,
    needs_bound: bool,
    obligation: _Use,
) -> Iterator[tuple[ast.AST, bool, _Use]]:
    """Follow the supported expression to a binding, governed use or discard."""
    value: ast.AST = load
    while (owner := parents.get(value)) is not None:
        if isinstance(owner, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and owner.value is value:
            yield owner, needs_bound, obligation
            if not isinstance(owner, ast.NamedExpr):
                return
        elif obligation is _Use.SQL:
            # Reading compiler metadata does not route the compiled SQL.
            if not isinstance(owner, ast.Attribute) or owner.attr != "sql":
                break
            obligation = _Use.VALUE
        elif needs_bound:
            # The aggregate consumers decide on the bounded plan. Passing
            # raw mandatory IDs to the decision would bypass the bound.
            if isinstance(owner, ast.keyword) and owner.arg == "population_defining_table_ids":
                plan = parents.get(owner)
                if not isinstance(plan, ast.Call) or _qualified_name(plan.func) != "aggregate_plan_upper_bound":
                    break
                needs_bound = False
                value = plan
                continue
            if not isinstance(owner, ast.Call) or _qualified_name(owner.func) not in {"set", "frozenset"}:
                break
        elif obligation in (_Use.RETAIN_TABLES, _Use.CHECK_RETAINED):
            # Validation cannot substitute for adding both endpoints to the
            # retained set and checking that set against the supplied plan.
            if isinstance(owner, ast.Call) and _qualified_name(owner.func) in {"set", "frozenset"}:
                value = owner
                continue
            if obligation is _Use.RETAIN_TABLES and _unions_with_kept(owner, value):
                obligation = _Use.CHECK_RETAINED
            elif obligation is _Use.CHECK_RETAINED and _checks_candidate_plan(value, parents):
                yield owner, needs_bound, obligation
                return
            else:
                break
        elif obligation is _Use.REFUSAL and _controls_refusal(value, parents, allow_continue=True):
            yield owner, needs_bound, obligation
            return
        elif isinstance(owner, (ast.Return, ast.Yield, ast.YieldFrom)):
            if obligation is _Use.VALUE:
                yield owner, needs_bound, obligation
            return
        elif isinstance(owner, (ast.For, ast.AsyncFor)) and owner.iter is value:
            yield owner, needs_bound, obligation
            return
        elif isinstance(owner, ast.Call) and owner.func is not value:
            call_name = _qualified_name(owner.func)
            if (obligation is _Use.IMPACT_SCOPE and call_name == "scope_population") or (
                obligation is _Use.VALUE and call_name in _GOVERNED_EFFECTS and isinstance(parents.get(owner), ast.Await)
            ):
                yield owner, needs_bound, obligation
                return
            if call_name == "population_proven" and obligation is _Use.ADMISSION:
                if not isinstance(value, ast.keyword) or value.arg != "plan_table_ids":
                    break
                obligation = _Use.REFUSAL
            elif call_name == "AggregatePopulationPlan" and obligation in (_Use.REFRESH_PLAN, _Use.FINGERPRINT):
                field = "plan_table_ids" if obligation is _Use.REFRESH_PLAN else "fingerprint"
                if not isinstance(value, ast.keyword) or value.arg != field:
                    break
                obligation = _Use.VALUE
            elif call_name == "_fingerprint" and obligation in _FINGERPRINT_ARGUMENTS:
                if not isinstance(value, ast.keyword) or value.arg != _FINGERPRINT_ARGUMENTS[obligation]:
                    break
                obligation = _Use.FINGERPRINT
            elif call_name == "keys.select":
                # BuildJoinKeys wraps the source SQL. Its connector argument
                # cannot carry that SQL, and the result still needs a sink.
                if obligation is not _Use.VALUE or not owner.args or owner.args[0] is not value:
                    break
            elif call_name not in _GOVERNED_VALUE_CALLS and not (
                isinstance(owner.func, ast.Attribute) and owner.func.attr == "join"
                and isinstance(owner.func.value, ast.Constant) and isinstance(owner.func.value.value, str)
            ):
                break
        elif isinstance(owner, ast.Compare):
            if not all(isinstance(op, (ast.In, ast.NotIn, ast.LtE)) for op in owner.ops):
                break
            if (
                obligation is _Use.PLAN_FILTER and owner.comparators == [value]
                and isinstance(owner.ops[0], ast.NotIn)
                and isinstance(parents.get(owner), ast.comprehension)
            ):
                obligation = _Use.REFUSAL
        elif isinstance(owner, ast.comprehension) and (owner.iter is value or value in owner.ifs):
            # A refusal-only consumer can reject an incompatible saved join.
            # Merely iterating a plan or an impact set proves neither use.
            if obligation is _Use.JOIN_CHOICE and owner.iter is value:
                generator = parents.get(owner)
                if not isinstance(generator, (ast.GeneratorExp, ast.ListComp)) or not (
                    isinstance(generator.elt, ast.Compare)
                    or any(isinstance(test, ast.Compare) for test in owner.ifs)
                ):
                    break
                obligation = _Use.REFUSAL
        elif isinstance(owner, (ast.IfExp, ast.Subscript)):
            if (isinstance(owner, ast.IfExp) and owner.test is value) or (
                isinstance(owner, ast.Subscript) and owner.value is not value
            ):
                break
        elif isinstance(owner, ast.Lambda):
            call = parents.get(owner)
            if not isinstance(call, ast.Call) or _qualified_name(call.func) != "scope_population" or any(
                isinstance(arg, ast.arg) and arg.arg == load.id for arg in ast.walk(owner.args)
            ):
                break
        elif not isinstance(owner, (
            ast.Attribute, ast.Await, ast.keyword, ast.BinOp, ast.BoolOp, ast.UnaryOp,
            ast.Tuple, ast.List, ast.Set, ast.Dict, ast.GeneratorExp, ast.ListComp, ast.SetComp,
        )):
            break
        value = owner


def _ordered_value_has_governed_use(
    function_node: ast.AST,
    parents: Mapping[ast.AST, ast.AST],
    name: str,
    definition: ast.AST,
    *,
    seen: set[tuple[str, ast.AST, bool, _Use]],
    needs_bound: bool = False,
    obligation: _Use = _Use.VALUE,
) -> bool:
    """Follow a graph transformation through bindings until a governed use."""
    state = (name, definition, needs_bound, obligation)
    if state in seen:
        return False
    seen.add(state)
    after = _binding_position(definition)
    events = []
    for event in _walk_function(function_node, include_lambdas=True):
        if not isinstance(event, ast.Name) or event.id != name or _opposite_if_arms(event, definition, parents):
            continue
        position = _node_position(event)
        if isinstance(event.ctx, ast.Store):
            binding = _store_owner(event, parents)
            if isinstance(binding, ast.AnnAssign) and binding.value is None:
                continue  # A local annotation alone does not replace its value.
            if isinstance(binding, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For, ast.AsyncFor)):
                position = _binding_position(binding)
        if position > after:
            events.append((position, event))
    for _, event in sorted(events, key=lambda item: item[0]):
        if isinstance(event.ctx, (ast.Store, ast.Del)):
            return False
        for use, next_needs_bound, next_obligation in _governed_value_uses(
            event, parents, needs_bound=needs_bound, obligation=obligation,
        ):
            if not isinstance(use, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For, ast.AsyncFor)):
                return True
            if any(
                _ordered_value_has_governed_use(
                    function_node, parents, target, use, seen=seen,
                    needs_bound=next_needs_bound, obligation=next_obligation,
                )
                for target in _binding_target_names(use)
            ):
                return True
        # The same value may still reach a later use via its original name.
    return False


def _constant_reaches_sink(
    node: ast.AST, symbol: str, parents: Mapping[ast.AST, ast.AST],
) -> bool:
    field = "schema" if symbol == "NQ_POPULATION_CONTRACT_VERSION" else "force_route"
    for load in _walk_function(node):
        if not isinstance(load, ast.Name) or load.id != symbol:
            continue
        payload = parents.get(load)
        if not isinstance(payload, ast.Dict) or not any(
            value is load and isinstance(key, ast.Constant) and key.value == field
            for key, value in zip(payload.keys, payload.values)
        ):
            continue
        assignment = parents.get(payload)
        if isinstance(assignment, ast.Assign) and any(
            _ordered_value_reaches_sink(node, parents, name, _node_position(assignment), seen=set())
            for name in _target_names(assignment)
        ):
            return True
    return False


def _call_carries_input(call: ast.Call, node: ast.AST, spec: ConsumerSpec, symbol: str) -> bool:
    if symbol == "client.post":
        name = "body"
        argument = next((kw.value for kw in call.keywords if kw.arg == "json"), None)
    elif symbol == "plan_join_tree" and spec.function == "_build_joined_from_clause":
        name = "required_table_ids"
        argument = call.args[1] if len(call.args) > 1 else next((
            kw.value for kw in call.keywords if kw.arg == "required_table_ids"
        ), None)
    else:
        return True
    return _uses_original_input(node, call, argument, {name})


def _uses_original_input(
    node: ast.AST, call: ast.Call, argument: ast.AST | None, names: set[str],
    *, after: tuple[int, int] = (-1, -1),
) -> bool:
    if not isinstance(argument, ast.Name) or argument.id not in names:
        return False
    return after < _node_position(call) and not any(
        isinstance(child, ast.Name) and child.id == argument.id and isinstance(child.ctx, (ast.Store, ast.Del))
        and after < _node_position(child) < _node_position(call)
        for child in _walk_function(node)
    )


def _walk_function(node: ast.AST, *, include_lambdas: bool = False):
    """Walk a function body without giving nested, uncalled functions credit."""
    pending = list(node.body)
    while pending:
        child = pending.pop()
        yield child
        if isinstance(child, ast.Lambda):
            if include_lambdas:
                pending.append(child.body)
        elif not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            pending.extend(ast.iter_child_nodes(child))


def _audit_function(
    spec: ConsumerSpec,
    node: ast.AST,
    aliases: Mapping[str, str],
) -> list[str]:
    problems = []
    parents = _parent_map(node)
    calls_by_symbol: dict[str, list[ast.Call]] = {symbol: [] for symbol in spec.required_symbols}
    for child in _walk_function(node):
        if isinstance(child, ast.Call):
            name = _resolved_call_name(child, aliases)
            if name in calls_by_symbol:
                calls_by_symbol[name].append(child)

    for symbol in spec.required_symbols:
        if symbol in _CONSTANTS:
            if not _constant_reaches_sink(node, symbol, parents):
                problems.append(
                    f"{spec.path}:{spec.function}: required value {symbol} is not propagated ({spec.note})"
                )
            continue
        calls = calls_by_symbol[symbol]
        if not calls:
            problems.append(
                f"{spec.path}:{spec.function}: required AST call {symbol} is missing ({spec.note})"
            )
            continue
        for call in calls:
            if not _call_carries_input(call, node, spec, symbol) or not _call_has_result_flow(
                call, node, parents, symbol, obligation=spec.obligation,
                subscript_keys=_RESULT_SUBSCRIPT_KEYS.get((spec.path, spec.function, symbol), frozenset()),
            ):
                problems.append(
                    f"{spec.path}:{spec.function}: {symbol} call result is not propagated ({spec.note})"
                )
    return problems


def _production_python_files(root: Path) -> list[tuple[Path, str]]:
    """Every non-test Python file under *root*, with its root-relative path.

    Excluded folders are never entered, so the walk does not visit the many
    files of virtual environments and caches.
    """
    found: list[tuple[Path, str]] = []
    base = str(root)
    for directory, subdirs, files in os.walk(base):
        subdirs[:] = [d for d in subdirs if d not in _EXCLUDED_PARTS]
        rel_dir = os.path.relpath(directory, base).replace(os.sep, "/")
        rel_dir = "" if rel_dir == "." else rel_dir + "/"
        if "/tests/" in f"/{rel_dir}" or rel_dir.startswith("tests/"):
            continue
        for name in files:
            if name.endswith(".py"):
                found.append((Path(directory, name), rel_dir + name))
    return sorted(found, key=lambda item: item[1])


# Audit process only. Keep one version per current source path, no tenant
# data. Each scan prunes removed paths. Restart reparses from the checkout.
_FileFacts = tuple[bool, tuple[str, ...], tuple[str, ...]]
_FILE_FACTS: dict[str, tuple[tuple[str, int, int], _FileFacts]] = {}


def _file_facts(
    path: Path, rel: str, override: str | None,
) -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
    """Whether a file imports the shared contract, and its function names.

    Parsed once per file version. A test's substituted source is always parsed;
    an unchanged file is remembered by its size and modification time, so
    repeated audits in one process do not parse the repository again.
    """
    if override is not None:
        tree = ast.parse(override, filename=str(path))
        aliases, unknown = _import_aliases(tree, rel)
        return bool(aliases), tuple(unknown), tuple(_function_nodes(tree))
    stat = path.stat()
    key = (rel, stat.st_size, stat.st_mtime_ns)
    cached = _FILE_FACTS.get(str(path))
    if cached is None or cached[0] != key:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases, unknown = _import_aliases(tree, rel)
        facts = (bool(aliases), tuple(unknown), tuple(_function_nodes(tree)))
        _FILE_FACTS[str(path)] = (key, facts)
        return facts
    return cached[1]


def audit_consumer_inventory(
    repository_root: Path | None = None,
    *,
    source_overrides: Mapping[str, str] | None = None,
) -> list[str]:
    """Return fail-closed inventory violations (empty means covered).

    ``source_overrides`` is a test seam: mutation tests can remove a contract
    call without editing the checkout and must then observe a violation.
    """
    root = repository_root or _root()
    overrides = source_overrides or {}
    problems: list[str] = []
    inventory_by_path: dict[str, dict[str, ConsumerSpec]] = {}
    for spec in CONSUMER_INVENTORY:
        functions = inventory_by_path.setdefault(spec.path, {})
        if spec.function in functions:
            problems.append(f"{spec.path}: duplicate inventory entry for {spec.function}")
        functions[spec.function] = spec

    for rel, specs_by_function in inventory_by_path.items():
        path = root / rel
        try:
            source = overrides[rel] if rel in overrides else path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (OSError, SyntaxError) as exc:
            problems.append(f"{rel}: cannot parse inventory consumer: {exc}")
            continue
        functions = _function_nodes(tree)
        aliases, _ = _import_aliases(tree, rel)
        for name, spec in specs_by_function.items():
            node = functions.get(name)
            if node is None:
                problems.append(f"{rel}: missing inventoried function {name}")
                continue
            problems.extend(_audit_function(spec, node, aliases))

    # Alias/import discovery: a new production import of one of the shared
    # contract primitives must be inventoried instead of hiding behind an
    # unclassified wrapper or re-export.  Tests are excluded because they are
    # evidence, not production consumers.
    #
    # Name-based discovery is deliberately limited to a known production
    # surface.  If a new builder-shaped function appears there without a
    # corresponding inventory row, fail closed; arbitrary future syntax is
    # outside this guard's claim and remains a review obligation.
    name_surface = ("services/", "shared/")
    files = _production_python_files(root)
    paths = {str(path) for path, _ in files}
    for key in list(_FILE_FACTS):
        if key not in paths:
            _FILE_FACTS.pop(key, None)
    for path, rel in files:
        try:
            imports_contract, unknown_imports, function_names = _file_facts(path, rel, overrides.get(rel))
        except (OSError, SyntaxError) as exc:
            problems.append(f"{rel}: cannot parse production consumer scan: {exc}")
            continue
        for item in unknown_imports:
            problems.append(f"{rel}: unknown contract import shape {item}")
        if imports_contract and rel not in inventory_by_path:
            problems.append(
                f"{rel}: shared G3 builder/contract import is not in "
                "CONSUMER_INVENTORY"
            )
        if not rel.startswith(name_surface):
            continue
        for name in function_names:
            if not any(fragment in name for fragment in DISCOVERY_NAME_FRAGMENTS):
                continue
            if name not in inventory_by_path.get(rel, {}):
                problems.append(f"{rel}: unclassified builder-shaped function {name}")
    return problems
