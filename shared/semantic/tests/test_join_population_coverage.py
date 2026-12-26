"""Fail-closed inventory guards for G3 consumers and wrappers."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from shared.semantic.join_population_coverage import audit_consumer_inventory

ROOT = Path(__file__).resolve().parents[3]


def _mutate_consumer(path: str, function: str, old: str, new: str) -> str:
    """Return ``path``'s source with ``old`` replaced inside ``function`` only.

    A marker that also occurs in another function must never mutate a consumer
    other than the one the test asserts about, so it has to occur exactly once
    in the named function.
    """
    source = (ROOT / path).read_text(encoding="utf-8")
    [node] = [
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function
    ]
    segment = ast.get_source_segment(source, node)
    assert source.count(segment) == 1 and segment.count(old) == 1, (path, function, old)
    return source.replace(segment, segment.replace(old, new))


def test_every_inventoried_production_consumer_is_wired():
    """The production inventory covers every wired consumer, including the saved-path population check."""
    assert audit_consumer_inventory(ROOT) == []


def test_pocket_refresh_explain_sql_field_can_flow_through_an_alias():
    path = "shared/pocket/refresh.py"
    mutated = _mutate_consumer(
        path, "_get_rewritten_sql",
        '    return result["rewritten_query"]',
        '    query = result["rewritten_query"]\n    return query',
    )
    assert audit_consumer_inventory(ROOT, source_overrides={path: mutated}) == []


@pytest.mark.parametrize("replacement", ['result["pocket_population"]', "result"])
def test_pocket_refresh_must_return_the_explain_sql_field(replacement):
    path = "shared/pocket/refresh.py"
    mutated = _mutate_consumer(
        path, "_get_rewritten_sql",
        '    return result["rewritten_query"]',
        f"    return {replacement}",
    )
    problems = audit_consumer_inventory(ROOT, source_overrides={path: mutated})
    assert any(
        "shared/pocket/refresh.py:_get_rewritten_sql: explain_source_query call result is not propagated"
        in problem for problem in problems
    )


def test_aggregate_compilation_metadata_does_not_prove_sql_flow():
    path = "shared/semantic/aggregate_model_query.py"
    mutated = _mutate_consumer(
        path, "compile_aggregate_model_query",
        'rewritten_query = compiled.get("rewritten_query")',
        'rewritten_query = compiled.get("materialization_source_schema")',
    )
    problems = audit_consumer_inventory(ROOT, source_overrides={path: mutated})
    assert any(
        "shared/semantic/aggregate_model_query.py:compile_aggregate_model_query: "
        "_compile_build_query call result is not propagated" in problem for problem in problems
    )


def test_projection_only_mutation_is_rejected_by_inventory():
    path = "services/query-router/src/rewrite/table_resolution.py"
    mutated = _mutate_consumer(
        path, "_resolve_required_and_base_tables",
        "augment_required_table_ids(\n        required_table_ids,",
        "removed_population_contract(\n        required_table_ids,",
    )
    problems = audit_consumer_inventory(ROOT, source_overrides={path: mutated})
    assert any("table_resolution.py:_resolve_required_and_base_tables" in problem for problem in problems)


def test_no_column_binder_must_carry_the_population_closure():
    """The named result carrier counts only when it returns the closure: a binder
    that computes it and returns something else is rejected."""
    path = "services/query-router/src/rewrite/source_graph.py"
    mutated = _mutate_consumer(
        path, "_bind_no_column_source_graph",
        "        required, graph_base, security_owner_table_ids,\n    )",
        "        {graph_base.id}, graph_base, security_owner_table_ids,\n    )",
    )
    problems = audit_consumer_inventory(ROOT, source_overrides={path: mutated})
    assert any("source_graph.py:_bind_no_column_source_graph" in problem for problem in problems)


def test_dead_contract_call_mutation_is_rejected_by_inventory():
    """Bug-8745: a bare shared call is not a serving contract."""
    path = "services/query-router/src/rewrite/table_resolution.py"
    mutated = _mutate_consumer(
        path, "_resolve_required_and_base_tables",
        "_required_with_population = augment_required_table_ids(",
        "augment_required_table_ids(",
    )
    problems = audit_consumer_inventory(ROOT, source_overrides={path: mutated})
    assert any(
        "table_resolution.py:_resolve_required_and_base_tables" in problem
        and "not propagated" in problem
        for problem in problems
    )


def test_discarded_contract_result_mutation_is_rejected_by_inventory():
    """Bug-8745: assigning the closure to an unused name must fail closed."""
    path = "services/query-router/src/rewrite/raw_sql.py"
    mutated = _mutate_consumer(
        path, "rewrite_for_raw",
        "population_required = augment_required_table_ids(",
        "_discarded_population_required = augment_required_table_ids(",
    )
    problems = audit_consumer_inventory(ROOT, source_overrides={path: mutated})
    assert any(
        "raw_sql.py:rewrite_for_raw" in problem
        and "not propagated" in problem
        for problem in problems
    )


def test_bug_l3_r1_b02_overwrite_after_contract_call_is_rejected():
    """An assigned contract value killed before the plan sink must fail."""
    path = "services/query-router/src/rewrite/raw_sql.py"
    marker = "    if population_required is None:\n"
    mutated = _mutate_consumer(
        path, "rewrite_for_raw", marker,
        "    population_required = set()  # L3-R1-B02 overwrite mutation\n" + marker,
    )
    problems = audit_consumer_inventory(ROOT, source_overrides={path: mutated})
    assert any(
        "raw_sql.py:rewrite_for_raw" in problem
        and "not propagated" in problem
        for problem in problems
    )


def test_bug_l3_r1_b02_vacuous_observation_before_overwrite_fails_closed():
    """Bug L3-R1-B02: observation calls are not serving sinks."""
    path = "services/query-router/src/rewrite/raw_sql.py"
    marker = "    if population_required is None:\n"
    mutated = _mutate_consumer(
        path, "rewrite_for_raw", marker,
        "    tuple(population_required)  # vacuous observation mutation\n"
        "    population_required = set()  # kill before serving sink\n"
        + marker,
    )
    problems = audit_consumer_inventory(ROOT, source_overrides={path: mutated})
    assert any(
        "raw_sql.py:rewrite_for_raw" in problem
        and "not propagated" in problem
        for problem in problems
    )


@pytest.mark.parametrize(
    "consumer, marker",
    [
        ("_build_persona_star_sql", "augment_required_table_ids(\n        required_table_ids, joins,"),
        ("_population_star_from_clause", "augment_required_table_ids(\n        {selected_base.id}, selected_joins,"),
    ],
)
def test_source_star_consumers_require_population_closure(consumer, marker):
    """Bug-14544: both star routes must carry the model's population closure."""
    path = "services/query-router/src/rewrite/source_sql.py"
    mutated = _mutate_consumer(
        path, consumer, marker, marker.replace("augment_required_table_ids", "projection_only"),
    )
    problems = audit_consumer_inventory(ROOT, source_overrides={path: mutated})
    assert any(f"{path}:{consumer}:" in problem for problem in problems)


def test_matcher_population_field_mutation_is_rejected_by_inventory():
    path = "services/query-router/src/routing/pocket_matcher.py"
    mutated = _mutate_consumer(
        path, "_edges_from_rows",
        "population_participation=normalized_population_participation(row),", "",
    )
    problems = audit_consumer_inventory(ROOT, source_overrides={path: mutated})
    assert any("pocket_matcher.py:_edges_from_rows" in problem for problem in problems)


@pytest.mark.parametrize(
    "path, consumer, old, replacement",
    [
        (
            "services/model-service/src/api/_artifact_reuse.py", "_publication_closure",
            "needed_table_ids=required", "needed_table_ids=needed",
        ),
        (
            "services/query-router/src/rewrite/source_sql.py", "_build_source_sql",
            ") = _bind_source_dependency_graph(",
            ") = (_bind_source_dependency_graph, projection_only)[1](",
        ),
        (
            "services/query-router/src/rewrite/source_sql.py", "_build_source_sql",
            "    # The binding seam retains the full graph",
            "    required_table_ids, _ = {base_table.id}, None\n"
            "    # The binding seam retains the full graph",
        ),
        (
            "services/scheduler/src/jobs/full_refresh.py", "_full_refresh_aggregate_locked",
            "if _population_refusal:",
            "if unrelated_refusal:",
        ),
        (
            "services/scheduler/src/jobs/incremental_refresh.py", "_incremental_refresh_aggregate_locked",
            "plan=_population_plan,",
            "plan=unrelated_plan,",
        ),
        (
            "services/query-router/src/rewrite/joins.py", "_build_joined_from_clause",
            "base_table_id, required_table_ids, joins,",
            "base_table_id, {base_table_id}, joins,",
        ),
        (
            "shared/governed_router.py", "explain_source_query",
            "json=body,",
            "json={**body, 'force_route': None},",
        ),
        (
            "services/query-router/src/routing/pocket_population.py", "population_proven",
            "    if population_tables is None or not population_tables.issubset(graph.table_ids):\n"
            "        return False\n"
            "    if not population_tables.issubset(_reachable_from(kept, graph)):\n"
            "        return False\n"
            "    kept = frozenset(set(kept) | set(population_tables))",
            "    if population_tables is None or any(\n"
            "        table_id not in graph.table_ids\n"
            "        for table_id in population_tables\n"
            "    ):\n"
            "        return False\n"
            "    if not population_tables.issubset(_reachable_from(kept, graph)):\n"
            "        return False",
        ),
        (
            "services/query-router/src/routing/pocket_population.py", "population_proven",
            "if not kept.issubset(plan):",
            "if not frozenset(query_table_ids).issubset(plan):",
        ),
        (
            "services/query-router/src/routing/aggregate_population.py", "aggregate_population_proven",
            "plan_table_ids=plan,",
            "plan_table_ids=population_tables,",
        ),
        (
            "shared/semantic/aggregate_refresh_population.py", "compute_aggregate_population_plan",
            "plan_table_ids=frozenset(plan_bound),",
            "plan_table_ids=frozenset(needed),",
        ),
        (
            "shared/semantic/aggregate_refresh_population.py", "compute_aggregate_population_plan",
            "plan_table_ids=plan_bound,",
            "plan_table_ids=needed,",
        ),
        (
            "shared/semantic/aggregate_refresh_population.py", "compute_aggregate_population_plan",
            "        plan_table_ids=plan_bound,\n"
            "        population_defining_table_ids=population_tables,",
            "        plan_table_ids=plan_bound,\n"
            "        population_defining_table_ids=frozenset(),",
        ),
        (
            "shared/semantic/aggregate_refresh_population.py", "compute_aggregate_population_plan",
            "        fingerprint=fp,",
            "        fingerprint=None,",
        ),
        (
            "services/query-router/src/routing/pocket_population.py", "population_proven",
            "    kept = frozenset(set(kept) | set(population_tables))",
            "    frozenset(set(kept) | set(population_tables))",
        ),
        (
            "services/query-router/src/routing/pocket_population.py", "population_proven",
            "    kept = frozenset(set(kept) | set(population_tables))",
            "    unused_kept = frozenset(set(kept) | set(population_tables))",
        ),
        (
            "services/query-router/src/routing/pocket_population.py", "population_proven",
            "    kept = frozenset(set(kept) | set(population_tables))",
            "    kept = frozenset(set(kept) | set(population_tables))\n"
            "    del kept\n"
            "    kept = frozenset(query_table_ids)",
        ),
        (
            "services/query-router/src/routing/pocket_population.py", "population_proven",
            "    kept = frozenset(set(kept) | set(population_tables))",
            "    kept = frozenset(set(kept) | set(population_tables.intersection(())))",
        ),
        (
            "services/optimizer/src/lifecycle/creator.py", "_narrow_effective_measures_to_query_population",
            "outside = sorted(t for t in tables if t not in plan_bound)",
            "outside = sorted(t for t in tables if t not in table_ids)",
        ),
        (
            "shared/model_change_impact.py", "model_change_impact",
            "scope_population(snapshot, lambda _group, members: endpoints <= members)",
            "scope_population(snapshot, lambda _group, members: False)",
        ),
        (
            "services/optimizer/src/lifecycle/creator.py", "_create_aggregate_impl",
            "keys.select(compiled_query.sql)",
            "keys.select(sealed_sql, compiled_query.sql)",
        ),
        (
            "services/scheduler/src/jobs/full_refresh.py", "_full_refresh_aggregate_locked",
            "build_sql = keys.select(compiled_query.sql)",
            "unused = keys.select(compiled_query.sql)\n        build_sql = sealed_sql",
        ),
        (
            "services/scheduler/src/jobs/incremental_refresh.py", "_incremental_refresh_aggregate_locked",
            "+ compiled_query.sql",
            "+ sealed_sql",
        ),
        (
            "services/query-router/src/rewrite/raw_sql.py", "rewrite_for_raw",
            "    from_clause = _build_joined_from_clause(\n        base_table_id=base_table_id, required_table_ids=population_required,",
            "    _build_joined_from_clause(\n        base_table_id=base_table_id, required_table_ids=population_required,",
        ),
    ],
)
def test_consumer_must_use_its_governed_delegate(path, consumer, old, replacement):
    """Dead names, discarded results and substituted inputs fail (Bug-14544, Bug-18081, Bug-18378)."""
    mutated = _mutate_consumer(path, consumer, old, replacement)
    problems = audit_consumer_inventory(ROOT, source_overrides={path: mutated})
    expected = f"{path}:{consumer}:"
    if consumer in {"population_proven", "aggregate_population_proven"}:
        expected += " population_defining_table_ids call result is not propagated"
    assert any(problem.startswith(expected) for problem in problems), problems


def test_each_explain_route_must_use_the_governed_preparation():
    path = "services/query-router/src/api/query_explain.py"
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    [handler] = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_handle_explain"
    ]
    routes = [
        node for node in ast.walk(handler)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_route_prepared_query"
    ]
    assert routes
    for route in routes:
        # Leave the sibling routes intact so they cannot mask a substituted input.
        argument = route.args[0] if route.args else next(
            kw.value for kw in route.keywords if kw.arg == "preparation"
        )
        original = argument.id
        argument.id = "unrelated_preparation"
        problems = audit_consumer_inventory(ROOT, source_overrides={path: ast.unparse(tree)})
        argument.id = original
        assert any(problem.startswith(
            f"{path}:_handle_explain: _owner_api_governed_query._prepare_governed_query "
            "call result is not propagated"
        ) for problem in problems), (route.lineno, problems)


def test_population_proof_follows_a_later_use_through_reassignment():
    path = "services/query-router/src/routing/pocket_population.py"
    mutated = _mutate_consumer(
        path, "population_proven",
        "    kept = frozenset(set(kept) | set(population_tables))",
        "    unused_kept = frozenset(set(kept) | set(population_tables))\n"
        "    population_tables = frozenset(population_tables)\n"
        "    kept = frozenset(set(kept) | set(population_tables))",
    )
    assert audit_consumer_inventory(ROOT, source_overrides={path: mutated}) == []


@pytest.mark.parametrize(
    "statement, problem",
    [
        ("from shared.semantic import join_population_serving as population", "not in CONSUMER_INVENTORY"),
        ("from . import join_population_serving as population", "not in CONSUMER_INVENTORY"),
        ("from .join_population_serving import augment_required_table_ids", "not in CONSUMER_INVENTORY"),
        ("from .join_population_serving import *", "unknown contract import shape"),
        (
            "import shared.semantic as semantic\npopulation = semantic.join_population_serving",
            "unknown contract import shape",
        ),
        (
            "from importlib import import_module as load\npopulation = load('.join_population_serving', __package__)",
            "unknown contract import shape",
        ),
        (
            "from importlib import import_module as load\n"
            "population = load(name='.join_population_serving', package=__package__)",
            "unknown contract import shape",
        ),
        (
            "from importlib import import_module as load\npopulation = load(name='shared.semantic.join_population_serving')",
            "unknown contract import shape",
        ),
        (
            "population = __import__('join_population_serving', globals(), level=1)",
            "unknown contract import shape",
        ),
        (
            "semantic = __import__('shared.semantic', fromlist=['join_population_serving'])",
            "unknown contract import shape",
        ),
        (
            "from importlib import __import__ as load\n"
            "population = load(name='shared.semantic.join_population_serving', "
            "fromlist=['population_defining_table_ids'])",
            "unknown contract import shape",
        ),
        (
            "import importlib\n"
            "population = importlib.__import__('shared.semantic.join_population_serving', "
            "fromlist=['population_defining_table_ids'])",
            "unknown contract import shape",
        ),
        (
            "import importlib as il\n"
            "population = il.__import__('join_population_serving', globals(), "
            "fromlist=['population_defining_table_ids'], level=1)",
            "unknown contract import shape",
        ),
        (
            "from importlib import __import__ as load\n"
            "semantic = load('', globals(), None, ['join_population_serving'], 1)",
            "unknown contract import shape",
        ),
        (
            "from builtins import __import__ as load\n"
            "population = load(name='shared.semantic.join_population_serving')",
            "unknown contract import shape",
        ),
        (
            "import builtins as bi\npopulation = bi.__import__('join_population_serving', globals(), level=1)",
            "unknown contract import shape",
        ),
        (
            "import builtins\npopulation = builtins.__import__('shared.semantic.join_population_serving')",
            "unknown contract import shape",
        ),
        (
            "from importlib import *\npopulation = import_module('shared.semantic.join_population_serving')",
            "unknown contract import shape",
        ),
        (
            "from importlib import *\npopulation = import_module(name='shared.semantic.join_population_serving')",
            "unknown contract import shape",
        ),
        (
            "import importlib\nload = importlib.import_module\n"
            "population = load('.join_population_serving', 'shared.semantic')",
            "unknown contract import shape",
        ),
        (
            "population = __import__('shared').semantic.join_population_serving",
            "unknown contract import shape",
        ),
        (
            "from pkgutil import resolve_name\n"
            "population = resolve_name("
            "'shared.semantic.join_population_serving:"
            "population_defining_table_ids')",
            "unknown contract import shape",
        ),
        (
            "from pkgutil import resolve_name\n"
            "population = resolve_name("
            "'shared.semantic.join_population_serving."
            "population_defining_table_ids')",
            "unknown contract import shape",
        ),
        (
            "import pkgutil\nserving = pkgutil.resolve_name('shared.semantic:join_population_serving')",
            "unknown contract import shape",
        ),
    ],
)
def test_import_discovery_rejects_uninventoried_or_unknown_consumers(statement, problem):
    """Package, relative, dynamic and qualified-name imports cannot hide consumers.

    Covers Bug-14714, Bug-18080, Bug-18377 and Bug-18558.
    """
    path = "shared/semantic/graph_order.py"
    source = (ROOT / path).read_text(encoding="utf-8")
    problems = audit_consumer_inventory(ROOT, source_overrides={path: f"{source}\n{statement}\n"})
    assert any(item.startswith(f"{path}:") and problem in item for item in problems)
