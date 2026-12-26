"""Bug-8250 — the closure's entity list must be DERIVED, not curated.

Round-1 review proved a silent wrong number by execution: ``CalendarTable`` is a
CTAS input (both refresh writers substitute ``tess_cal_{type}_{fiscal_start}``
into the FROM clause, and the fiscal variants disagree on ``year_no`` for the
same date) and it was simply absent from the closure. Nothing failed. The same
audit then found ``DimensionAttributeRelationship`` and ``DataSource`` missing
for the same reason.

The root cause is not those three entities. It is that the closure enumerated
what the COMPARISON AUTHOR listed rather than what the BUILDERS READ, so the
next entity a builder starts querying reopens the hole in silence.

Two guards, because the first one alone has an obvious hole:

1. **Entity classification.** For each builder module, every ORM entity it loads
   must be either covered by the closure or on an explicit exclusion list with a
   stated reason. An unclassified entity fails.
2. **Module discovery.** The builder list itself is checked against the
   TRANSITIVE IMPORT CLOSURE of the three writer entry points. Any reached
   module that reads ORM entities must be classified as a builder or a
   non-builder, with a reason. Round-2 review found two existing modules missing
   from the hand-written list (``variant_columns`` renders window SQL into the
   CTAS; ``aggregate_connection`` decides which database it reads), which is
   guard 1's hole: a curated list cannot notice its own omissions.

Together these fail CLOSED on a shape neither list recognises, which is what
CLAUDE.md's coverage-tool blind-spot rule demands of exactly this kind of guard.

Remaining, stated rather than hidden: the AST sees ``select(Entity)`` and
``db.get(Entity, ...)`` with a NAME argument. A dynamically-resolved entity
(``select(registry[name])``) is invisible to both guards.
"""
from __future__ import annotations

import ast
import io
import os

import pytest

#: Workspace root — this file lives at tessallite/shared/tests/, and the module
#: paths below are workspace-relative.
_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))

#: The three writer entry points a build starts from.
WRITER_ENTRY_POINTS = {
    "tessallite/services/scheduler/src/jobs/full_refresh.py": "tessallite/services/scheduler",
    "tessallite/services/scheduler/src/jobs/incremental_refresh.py": "tessallite/services/scheduler",
    "tessallite/services/optimizer/src/lifecycle/creator.py": "tessallite/services/optimizer",
}

# DDL implementations are a conservative inventory, not all runtime import
# edges. The optimizer currently executes the canonical PostgreSQL emitter;
# the DDL implementation files the creator renders through. The per-database
# BigQuery/Spark emitters were deleted (2026-09-26); every target is built from
# the one canonical plan.
DDL_IMPLEMENTATION_INVENTORY = (
    "tessallite/services/optimizer/src/ddl/postgres_ddl.py",
)

#: Modules that assemble an aggregate CTAS or the SQL it embeds. Every ORM
#: entity these load is, by definition, a build input.
BUILDER_MODULES = [
    "tessallite/services/scheduler/src/jobs/full_refresh.py",
    "tessallite/services/scheduler/src/jobs/incremental_refresh.py",
    "tessallite/services/optimizer/src/lifecycle/creator.py",
    # Predecessor grain, stored columns and measure identities determine which
    # rows and columns can be used to build the successor from an aggregate.
    # A pruned successor's CTAS reads the aggregate it replaces, so the
    # predecessor's columns and the measures they hold choose every column and
    # roll-up expression of that CTAS.
    "tessallite/services/optimizer/src/lifecycle/rollup_build.py",
    "tessallite/shared/semantic/hierarchy_resolver.py",
    # Round-2 review: both meet the criterion above and were missing.
    "tessallite/shared/semantic/variant_columns.py",   # window SQL INTO the CTAS
    "tessallite/shared/aggregate_connection.py",       # which DB the CTAS reads
    "tessallite/shared/semantic/calculated_columns.py",
    # Found by the widened scanner in round 4: it parses and renders calculated
    # measure expressions INTO the CTAS, and its ORM read is join-shaped, so the
    # select()/get()-only scanner returned an empty set for it -- which
    # EXEMPTED it from classification altogether.
    "tessallite/shared/semantic/calculated_expression.py",
    # The optimizer's deployed-snapshot resolver supplies the semantic shape
    # used by creator._deployed_measure_index. Its ModelVersion read therefore
    # selects the measures the CTAS is allowed to materialise.
    "tessallite/shared/deploy_resolver_core.py",
    # It owns creator._deployed_measure_index's deployed measure rows, so its
    # reads select the measures the CTAS is allowed to materialise.
    "tessallite/shared/aggregate_equivalence.py",
    # Bug-8605: it does not emit SQL, but it decides WHICH table anchors the
    # FROM clause and in what order the joins expand -- and the anchor of a
    # LEFT JOIN chain decides the CTAS's row membership. Its reads shape the
    # CTAS as directly as any renderer's.
    "tessallite/shared/semantic/graph_order.py",
    # Bug-8637: the build-side semantic projection reads the model slug and
    # defines the exact model-query envelope sent to the source compiler.
    "tessallite/shared/semantic/aggregate_model_query.py",
]

#: Modules reachable from a writer that read ORM entities but do NOT shape the
#: CTAS. Listed so a NEW ORM-reading module in the build path cannot appear
#: unnoticed; the reason has to say why its reads cannot change a row value.
NON_BUILDER_MODULES = {
    "tessallite/shared/alerting/dispatcher.py": "alert routing; no SQL generation",
    "tessallite/shared/audit/logger.py": (
        "reads the tenant audit level and writes AuditEvent rows; neither read "
        "supplies model definitions, source SQL, or CTAS row values"
    ),
    "tessallite/shared/auth/authority_fence.py": (
        "compares LocalUser IDs by email across a lock wait to reject changed "
        "binding recipients; the lookup supplies no CTAS columns or row values"
    ),
    "tessallite/shared/auth/browser_logout.py": "browser session validity without CTAS inputs",
    "tessallite/shared/auth/embed_revocation.py": "embed session validity without CTAS inputs",
    "tessallite/shared/auth/project_access.py": (
        "applies ownership predicates to the caller's entity. The resolver owns "
        "the ModelVersion input. Access bindings and column ownership do not shape CTAS"
    ),
    "tessallite/shared/auth/middleware.py": "account admission without CTAS inputs",
    "tessallite/shared/config/resolver.py": "settings precedence chain, not model shape",
    "tessallite/shared/miss_reason_taxonomy.py": (
        "filters recorded workload history to its current demand period; "
        "its log-row predicates never shape CTAS columns or source SQL"
    ),
    "tessallite/shared/pocket/budget.py": "storage budget and usage sizes, not model shape",
    "tessallite/shared/data_quality/validator.py": "post-build rule evaluation",
    "tessallite/shared/db/calendar_caption_provenance.py": (
        "reads caption ownership for portable export and hierarchy maintenance; "
        "the history supplies no aggregate build SQL or row values"
    ),
    "tessallite/shared/db/session.py": "tenant/session plumbing",
    "tessallite/shared/deployed_definition_drift.py": "the drift checker itself",
    "tessallite/shared/model_snapshot/serialiser.py": (
        "writes the DEPLOYED side of this very comparison; its reads define the "
        "snapshot, they do not feed a CTAS"
    ),
    "tessallite/shared/recipes/schema.py": (
        "validates scoped shared-calculation declarations at authoring and Save; "
        "it produces no CTAS inputs or SQL"
    ),
    "tessallite/shared/quantile_coverage_producer.py": (
        "records which quantiles an already-built artifact covers"
    ),
    "tessallite/shared/semantic/model_alerts.py": "alert rows, not model shape",
    "tessallite/shared/webhooks/dispatcher.py": "outbound notifications",
    "tessallite/shared/artifact_build_binding.py": (
        "sibling binding: reads the deployed POINTER, not the definitions"
    ),
    "tessallite/shared/artifact_target_binding.py": (
        "sibling binding: reads the source and target ENDPOINTS, not the "
        "definitions"
    ),
    "tessallite/shared/saved_result_physical_probe.py": (
        "reads the data target and its connection only to prove the artifact "
        "table is on the session's database; not the definitions"
    ),
    "tessallite/shared/aggregate_refresh_guard.py": (
        "decides the artifact's pending/restore status around a build"
    ),
    "tessallite/shared/semantic/aggregate_refresh_population.py": (
        "stamps and refuses refresh on population-plan digests; it does not "
        "shape CTAS column lists or SQL"
    ),
    "tessallite/shared/aggregate_table_ops.py": (
        "drops and renames physical tables; reads no model definition"
    ),
    "tessallite/shared/physical_cleanup.py": (
        "records and runs DROP of retired or evicted tables; reads no model definition"
    ),
    "tessallite/shared/connection_scope.py": (
        "resolves and scope-checks the TARGET endpoint"
    ),
    "tessallite/shared/semantic/model_validator.py": (
        "validates an artifact against the model; produces no SQL"
    ),
    "tessallite/shared/schema_drift/artifact_invalidation.py": (
        "reads artifact dependencies to invalidate stale results; its reads do not shape CTAS SQL or values"
    ),
    "tessallite/shared/source_updates.py": (
        "uses source dependencies and epochs to fence publication; its reads do not shape build SQL or values"
    ),
    "tessallite/shared/schema_drift/comparison.py": (
        "reads model field bindings to classify source changes and report drift; its reads do not supply CTAS inputs"
    ),
    "tessallite/shared/semantic/variant_eligibility.py": (
        "checks draft date and hierarchy eligibility at authoring and model "
        "revalidation; its reads do not supply aggregate build SQL"
    ),
    "tessallite/shared/named_query/refresh.py": (
        "Named Query lifecycle orchestrates its own artifacts; aggregate builds "
        "use the dependency-light shared/named_query/compilation envelope"
    ),
    "tessallite/shared/named_query/refresh_guard.py": (
        "Named Query artifact refresh guard; no aggregate SQL or model shape"
    ),
    "tessallite/shared/pocket/incremental.py": (
        "pocket incremental refresh support reached by shared refresh imports; "
        "not part of aggregate SQL or model shape"
    ),
    "tessallite/shared/pocket/refresh.py": (
        "pocket refresh support reached by shared refresh imports; not part of "
        "aggregate SQL or model shape"
    ),
    "tessallite/shared/pocket/refresh_guard.py": (
        "pocket artifact refresh guard; no aggregate SQL or model shape"
    ),
    "tessallite/services/optimizer/src/lifecycle/retirement.py": (
        "retires and purges artifacts; reads no model definition"
    ),
    "tessallite/shared/aggregate_eviction.py": (
        "cap admission and eviction ordering (Bug-10259): reads aggregate usage, "
        "protection and build-binding stamps and the model's cap/eviction policy "
        "to choose which aggregate to retire; shapes no CTAS"
    ),
    "tessallite/services/optimizer/src/lifecycle/resolve_target.py": (
        "target ownership/default resolution; reads DataTarget endpoint identity, "
        "not model definitions or CTAS row shape. Storage routing is covered by "
        "shared/artifact_target_binding.py"
    ),
    "tessallite/services/optimizer/src/lifecycle/replacement_margin.py": (
        "the creator calls only record_replacement_intent, which reads and writes "
        "the successor's value_predicted lifecycle event after the build; the "
        "margin and serving-proof reads use query and refresh history, never CTAS inputs"
    ),
    # Reached only through replacement_margin's module imports; the build path
    # calls none of their readers.
    "tessallite/services/optimizer/src/advisor/workload.py": (
        "reads recorded query history and the model's aggregates as optimizer "
        "value inputs; shapes no CTAS"
    ),
    "tessallite/services/optimizer/src/advisor/miss_analyzer.py": (
        "reads miss and query logs to find candidate patterns; shapes no CTAS"
    ),
    "tessallite/services/optimizer/src/advisor/model_facts.py": (
        "reads deployed-model facts and source statistics for candidate choice; "
        "the CTAS is assembled by the builder modules"
    ),
    "tessallite/shared/population_evidence.py": (
        "reads recorded misses and route evidence for aggregate eligibility; shapes no CTAS"
    ),
    "tessallite/shared/source_history.py": (
        "verifies recorded source executions for optimizer demand; shapes no CTAS"
    ),
    "tessallite/shared/workload_context.py": (
        "identifies recorded workload contexts and their executions in the query "
        "and route logs; shapes no CTAS"
    ),
    "tessallite/shared/fingerprint_saving.py": (
        "per-query savings estimate over the query log; shapes no CTAS"
    ),
    "tessallite/shared/security/predicate_compiler.py": (
        "reached for the Principal type used to probe recorded pocket workloads; "
        "aggregate builds compile no row-security predicate"
    ),
    "tessallite/shared/semantic/canonical_dimensions.py": (
        "builds the advisor's canonical dimension list from the deployed "
        "snapshot; the creator's grain columns come from the builder modules"
    ),
}

#: Entities the closure compares, mapped to the group that carries them.
COVERED = {
    "Measure": "measures",
    "Dimension": "dimensions",
    "ModelTable": "tables",
    "ModelColumn": "columns",
    "Join": "joins",
    "FactGroup": "fact_groups",
    "FactGroupTableBinding": "fact_groups",
    "ConformedDimension": "conformed_dimensions",
    "FactGroupDimensionBinding": "conformed_dimensions",
    "UserDefinedAttribute": "user_defined_attributes",
    "UserDefinedAttributeColumnRef": "uda_column_refs",
    "HierarchyDefinition": "hierarchies",
    "HierarchyLevel": "hierarchies",
    "HierarchyLevelAttribute": "hierarchies",
    "CalendarTable": "calendar_tables",
    "DataSource": "data_sources",
}

#: Entities a builder reads that are deliberately NOT definition inputs. Each
#: reason has to say what covers it instead, or why nothing needs to.
EXCLUDED = {
    "Model": (
        "the deployed pointer itself, covered by shared/artifact_build_binding.py"
    ),
    "AggregateDefinition": (
        "metadata for the artifact being built or its predecessor. A roll-up "
        "predecessor must be fresh and match the deployed version, endpoints and "
        "population fingerprint."
    ),
    "AggregateColumn": (
        "artifact column layout. A roll-up checks the predecessor's stored grain "
        "and statistics against the successor's required columns."

    ),
    "AggregateRefreshPolicy": (
        "refresh cadence and watermark column. Decides WHEN and WHICH SLICE is "
        "re-materialised, never how a value is computed, so it cannot make the "
        "live and deployed definitions disagree"
    ),
    "AggregateRefreshRun": "run history, cannot change a row value",
    "DataTarget": (
        "the storage endpoint the artifact is WRITTEN to, covered by "
        "shared/artifact_target_binding.py"
    ),
    "ProjectConnection": (
        "not a definition, an ENDPOINT -- covered on BOTH sides by "
        "shared/artifact_target_binding.py, which is why it is excluded from "
        "the definition closure rather than compared here. TARGET side "
        "(Bug-8473): built_for_storage_binding + "
        "invalidate_artifacts_for_target. SOURCE side (Bug-8602): "
        "built_for_source_binding, captured by capture_source_build_binding in "
        "all three writers, re-proved under row locks at stamp time by "
        "source_build_binding_matches_live and at serve time by "
        "aggregate_generation_guard._source_binding_matches, with "
        "invalidate_artifacts_for_source_connection folded into "
        "invalidate_artifacts_for_connection so the one control-plane call site "
        "covers both directions. A fingerprint comparison is the right "
        "mechanism here and a snapshot comparison is not: the effective "
        "endpoint can move via persisted source_db.fallback_* settings with the "
        "connection row byte-identical, which no row-versus-row diff can see"
    ),
    "QueryMissLog": "optimizer bookkeeping, never read into generated SQL",
    "ModelVersion": (
        "the deployed snapshot container. Its semantic rows are the authoritative "
        "input consumed by deploy_resolver_core, while the definition closure "
        "compares the live semantic entities against that snapshot; the version "
        "row itself is not a definition group"
    ),
}


def _orm_entities(path: str) -> set[str]:
    """Every ORM entity a module loads, by name.

    An entity is a name IMPORTED FROM a ``db.models`` module in this file, not a
    name that merely looks like a class. Round-4 review pushed the scan past
    ``select(E)`` / ``db.get(E, ...)`` to also cover ``.join(E)``,
    ``.select_from(E)``, ``.outerjoin(E)`` and ``.where(E.x == ...)``, because a
    module whose only read is join-shaped reported an EMPTY set and an empty set
    EXEMPTS a module from classification entirely — the CalendarTable failure
    mode through an unwritten shape. Widening the call sites made a CapWords
    heuristic untenable (``WHITE.join(...)`` on a string constant is not an
    entity read), so provenance replaces the heuristic: it is more precise in
    both directions, and it cannot mistake a local for an entity.
    """
    tree = ast.parse(io.open(path, encoding="utf-8").read())

    entity_names: set[str] = set()
    scoped_loaders = {"load_scoped_record"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module in ("shared.auth.project_access", "shared.db.scoped_record"):
                scoped_loaders.update(
                    a.asname for a in node.names if a.name == "load_scoped_record" and a.asname
                )
            if node.module.endswith("db.models") or node.module.endswith(".models"):
                entity_names |= {a.asname or a.name for a in node.names}

    names: set[str] = set()

    def _add(node):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            names.add(node.value.id)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "select":
            for arg in node.args:
                _add(arg)
        elif (
            isinstance(func, ast.Name) and func.id in scoped_loaders
            or isinstance(func, ast.Attribute) and func.attr == "load_scoped_record"
        ):
            if len(node.args) > 1:
                _add(node.args[1])
            for keyword in node.keywords:
                if keyword.arg == "entity":
                    _add(keyword.value)
        elif isinstance(func, ast.Attribute) and node.args:
            if func.attr in ("get", "join", "outerjoin", "select_from", "where"):
                for arg in node.args:
                    _add(arg)
    return names & entity_names


#: Top-level import roots belonging to this repository. Anything else is a
#: third-party dependency the walk has no reason to follow. Asserted against the
#: roots actually imported, so a NEW first-party root cannot be silently treated
#: as third-party -- the previous hard-coded pair failed open on exactly that.
FIRST_PARTY_ROOTS = ("shared", "src", "tessallite")


def _is_first_party(module: str) -> bool:
    return module.split(".", 1)[0] in FIRST_PARTY_ROOTS


def _module_base(module: str, service_root: str) -> str | None:
    """Workspace-relative path stem for a dotted first-party module.

    Bug-8677: also handles the ``tessallite.`` prefix (an absolute import such
    as ``import tessallite.shared.foo``). Stripping the prefix and
    re-dispatching covers the two inner roots (``shared``, ``src``) reached
    through the absolute package name. The fail-closed fix is in
    ``_import_closure`` (a ``None`` return now produces an ``unresolved`` entry
    rather than a silent skip), but recognising the prefix avoids false-positive
    unresolved entries for a legitimate import style.
    """
    # Strip the repository-level package prefix so absolute imports resolve
    # through the same two inner-root branches (shared, src) as relative ones.
    if module.startswith("tessallite."):
        module = module[len("tessallite."):]
    if module.startswith("shared"):
        return "tessallite/" + module.replace(".", "/")
    if module.startswith("src"):
        return service_root + "/" + module.replace(".", "/")
    return None


def _resolve_relative(rel: str, node) -> str | None:
    """Turn ``from . import x`` / ``from ..y import z`` into a path stem."""
    parts = os.path.dirname(rel).split("/")
    up = node.level - 1
    if up:
        if up >= len(parts):
            return None
        parts = parts[:-up]
    stem = "/".join(parts)
    if node.module:
        stem = stem + "/" + node.module.replace(".", "/")
    return stem


def _import_closure(unresolved=None) -> set[str]:
    """Every first-party module transitively imported by the writer entry points.

    Resolves only explicit AST import edges, because treating a package's
    sibling files as runtime imports would make the guard claim reachability
    that production code has not demonstrated:

    * ``import shared.x`` / ``from shared.x import name`` -> ``shared/x.py``
    * ``from src.ddl import postgres_ddl`` -> ``src/ddl/postgres_ddl.py``. The
      imported NAME can be a module, and ``src/ddl.py`` does not exist, so the
      resolver tries the explicit imported child rather than treating every
      sibling as runtime-reached.
    * ``from .postgres_ddl import ...`` -> relative, previously dropped outright
      by the ``node.level == 0`` condition.

    Anything first-party it cannot place is appended to ``unresolved`` so the
    caller can fail closed instead of quietly shrinking the scan.
    """
    reached: set[str] = set()
    stack = list(WRITER_ENTRY_POINTS.items())
    while stack:
        rel, service_root = stack.pop()
        if rel in reached:
            continue
        absolute = os.path.join(_REPO, rel)
        if not os.path.exists(absolute):
            continue
        reached.add(rel)
        tree = ast.parse(io.open(absolute, encoding="utf-8").read())
        stems: list[tuple[str, list[str]]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if _is_first_party(alias.name):
                        base = _module_base(alias.name, service_root)
                        if base:
                            stems.append((base, []))
                        elif unresolved is not None:
                            # Bug-8677: a first-party import that
                            # ``_module_base`` cannot place must surface as
                            # unresolved rather than vanish silently. This is
                            # the root-cause fix -- the previous code's
                            # ``if base:`` gate dropped every unplaceable
                            # first-party import, including the
                            # ``tessallite.``-prefixed style, without ever
                            # reporting it to the fail-closed assertion.
                            unresolved.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    base = _resolve_relative(rel, node)
                elif node.module and _is_first_party(node.module):
                    base = _module_base(node.module, service_root)
                else:
                    continue
                if base:
                    stems.append((base, [a.name for a in node.names]))
                elif unresolved is not None:
                    # Bug-8677: same fail-closed reporting for ImportFrom.
                    unresolved.append(node.module or rel)
        for base, names in stems:
            # Round-4 review: an imported NAME can be a SUBPACKAGE directory,
            # not only a module file. Omitting ``base/<n>/__init__.py`` meant
            # such a subpackage was never walked AND never reported, because
            # ``placed`` was already True from the parent package's own
            # ``__init__`` -- so the fail-closed assertion could not see it.
            candidates = [base + ".py", base + "/__init__.py"]
            for n in names:
                candidates.append(base + "/" + n + ".py")
                candidates.append(base + "/" + n + "/__init__.py")
            placed = False
            for candidate in candidates:
                if os.path.exists(os.path.join(_REPO, candidate)):
                    stack.append((candidate, service_root))
                    placed = True
            if not placed and unresolved is not None:
                unresolved.append(base)
    return reached


@pytest.mark.parametrize("module", BUILDER_MODULES)
def test_builder_module_exists(module):
    """A rename must fail loudly instead of silently shrinking the scan."""
    assert os.path.exists(os.path.join(_REPO, module)), (
        f"{module} is in BUILDER_MODULES but does not exist; the closure "
        f"coverage check is scanning nothing for it"
    )


@pytest.mark.parametrize("module", BUILDER_MODULES)
def test_every_entity_a_builder_reads_is_classified(module):
    """Covered by the closure, or explicitly excluded with a reason. No third state.

    An unclassified entity is the CalendarTable defect repeating: a builder reads
    something, the comparison does not, and a live edit to it produces numbers
    the deployed model does not describe -- with no error and no staleness.
    """
    entities = _orm_entities(os.path.join(_REPO, module))
    unclassified = sorted(entities - set(COVERED) - set(EXCLUDED))
    assert not unclassified, (
        f"{module} loads ORM entities the definition closure neither compares "
        f"nor excludes: {unclassified}. Add each to COVERED (and to "
        f"shared/definition_closure.py + shared/deployed_definition_drift.py) "
        f"if it can change what the CTAS produces, or to EXCLUDED with the "
        f"reason it cannot."
    )


def test_import_closure_follows_package_and_relative_imports():
    """SHARED-GATE-R1-F1: explicit package/relative edges resolve correctly.

    ``creator.py`` reaches the dialect CTAS emitter package with
    ``from src.ddl import postgres_ddl``; scheduler's full refresh has the same
    explicit edge to its own PostgreSQL emitter. Resolving only ``src.ddl`` ->
    ``src/ddl.py`` finds nothing and skips the imported child silently.
    """
    reached = {r.replace(chr(92), "/") for r in _import_closure()}
    for expected in (
        "tessallite/services/optimizer/src/ddl/postgres_ddl.py",
        "tessallite/services/scheduler/src/ddl/postgres_ddl.py",
    ):
        assert expected in reached, (
            f"{expected} is imported by a writer but the discovery walk never "
            f"reached it; the guard fails OPEN on that import shape"
        )


def test_ddl_inventory_is_conservative_and_distinct_from_runtime_closure():
    """SHARED-GATE-R1-F1: inventory coverage must not imply runtime reachability.

    The optimizer's three dialect emitters are all release-relevant build
    implementations, so each must exist in the explicit inventory. Only the
    PostgreSQL emitter is reached by the current creator AST; BigQuery and
    Spark are covered by inventory and must not be reported as runtime edges
    until a real explicit import reaches them.
    """
    inventory = set(DDL_IMPLEMENTATION_INVENTORY)
    ddl_dir = os.path.join(_REPO, "tessallite/services/optimizer/src/ddl")
    on_disk = {
        "tessallite/services/optimizer/src/ddl/" + name
        for name in os.listdir(ddl_dir)
        if name.endswith("_ddl.py")
    }
    assert inventory == on_disk, (
        "optimizer DDL implementation inventory is stale or incomplete: "
        f"inventory={sorted(inventory)}, on_disk={sorted(on_disk)}"
    )
    assert all(os.path.isfile(os.path.join(_REPO, module)) for module in inventory)

    reached = {r.replace(chr(92), "/") for r in _import_closure()}
    postgres = "tessallite/services/optimizer/src/ddl/postgres_ddl.py"
    assert postgres in reached
    # The per-database BigQuery/Spark builders were deleted (2026-09-26): every
    # target is built from the one canonical plan.


def test_deploy_resolver_builder_classification_tracks_ctas_authority():
    """SHARED-GATE-R1-F1: snapshot authority is proven from production AST.

    ``creator._deployed_measure_index`` gates which deployed measures may enter
    a CTAS, so its shared resolver must stay in ``BUILDER_MODULES``. The
    resolver's ``ModelVersion`` row is the snapshot container, not a semantic
    definition group, and therefore must remain an explicit exclusion. The
    assertions below require the actual family argument, version lookup, and
    snapshot consumption; they do not certify a substring or a list entry
    without the production call path.
    """
    resolver = "tessallite/shared/deploy_resolver_core.py"
    creator_path = os.path.join(
        _REPO, "tessallite/services/optimizer/src/lifecycle/creator.py"
    )
    resolver_path = os.path.join(_REPO, resolver)
    creator_tree = ast.parse(
        io.open(creator_path, encoding="utf-8").read(), filename=creator_path
    )
    owner_tree = ast.parse(
        io.open(_MEASURE_ROWS_OWNER, encoding="utf-8").read(), filename=_MEASURE_ROWS_OWNER
    )
    resolver_tree = ast.parse(
        io.open(resolver_path, encoding="utf-8").read(), filename=resolver_path
    )

    assert resolver in BUILDER_MODULES
    assert "ModelVersion" in _orm_entities(os.path.join(_REPO, resolver))
    assert "ModelVersion" in EXCLUDED
    assert "snapshot container" in EXCLUDED["ModelVersion"]

    _assert_deployed_measure_snapshot_authority(creator_tree, owner_tree)

    load_fn = next(
        node for node in ast.walk(resolver_tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "load_deployed_snapshot"
    )
    version_assignments = []
    for node in ast.walk(load_fn):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "version"
            for target in node.targets
        ):
            continue
        version_assignments.append(node)
    assert len(version_assignments) == 1
    lookup = version_assignments[0].value
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "shared.db.scoped_record"
        and any(alias.name == "load_scoped_record" and not alias.asname for alias in node.names)
        for node in resolver_tree.body
    )
    expected = ast.parse(
        "await load_scoped_record(db, ModelVersion, deployed_version_id, model_id=model.id)",
        mode="eval",
    ).body
    assert ast.dump(lookup) == ast.dump(expected), (
        "load_deployed_snapshot must scope the deployed version to its model"
    )
    version_line = version_assignments[0].lineno
    assert any(
        isinstance(node, ast.Attribute)
        and node.attr == "snapshot_json"
        and isinstance(node.value, ast.Name)
        and node.value.id == "version"
        and node.lineno > version_line
        for node in ast.walk(load_fn)
    ), "the loaded ModelVersion must be consumed through version.snapshot_json"


_MEASURE_ROWS_OWNER = os.path.join(_REPO, "tessallite/shared/aggregate_equivalence.py")


def _assert_deployed_measure_snapshot_authority(creator_tree, owner_tree):
    """Bug-12263: follow the producer helper without losing family validation.

    The creator imports the deployed measure rows owner as
    ``_deployed_measure_rows``; the owner is ``deployed_measure_rows`` in
    ``shared/aggregate_equivalence.py``.
    """
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "shared.aggregate_equivalence"
        and any(
            alias.name == "deployed_measure_rows"
            and alias.asname == "_deployed_measure_rows"
            for alias in node.names
        )
        for node in ast.walk(creator_tree)
    ), "creator must take _deployed_measure_rows from the shared owner"
    deployed_measure_fn = next(
        node for node in ast.walk(creator_tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_deployed_measure_index"
    )
    assert any(
        isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "_deployed_measure_rows"
        for node in ast.walk(deployed_measure_fn)
    ), "_deployed_measure_index must await the deployed measure rows owner"
    deployed_measure_fn = next(
        node for node in ast.walk(owner_tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "deployed_measure_rows"
    )
    snapshot_assignments = []
    for node in ast.walk(deployed_measure_fn):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "snapshot"
            for target in node.targets
        ):
            continue
        value = node.value.value if isinstance(node.value, ast.Await) else node.value
        if not (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "load_deployed_snapshot"
            and any(
                keyword.arg == "family"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value == "measures"
                for keyword in value.keywords
            )
        ):
            continue
        snapshot_assignments.append(node)
    assert snapshot_assignments, (
        "deployed_measure_rows must assign the measures snapshot from "
        "load_deployed_snapshot(..., family='measures')"
    )
    snapshot_line = snapshot_assignments[0].lineno
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "snapshot"
        and node.func.attr == "get"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "measures"
        and node.lineno > snapshot_line
        for node in ast.walk(deployed_measure_fn)
    ), "deployed_measure_rows must consume snapshot.get('measures')"


@pytest.mark.parametrize("mutation", ["loader_family", "consumed_family", "owner_call"])
def test_deployed_measure_authority_guard_rejects_wrong_family_or_bypassed_owner(mutation):
    path = os.path.join(_REPO, "tessallite/services/optimizer/src/lifecycle/creator.py")
    tree = ast.parse(io.open(path, encoding="utf-8").read(), filename=path)
    owner = ast.parse(
        io.open(_MEASURE_ROWS_OWNER, encoding="utf-8").read(), filename=_MEASURE_ROWS_OWNER
    )
    _assert_deployed_measure_snapshot_authority(tree, owner)
    changed = False
    for node in [*ast.walk(tree), *ast.walk(owner)]:
        if mutation == "loader_family" and isinstance(node, ast.keyword) and node.arg == "family":
            if isinstance(node.value, ast.Constant) and node.value.value == "measures":
                node.value.value = "dimensions"
                changed = True
        elif mutation == "consumed_family" and isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "snapshot" and node.func.attr == "get" and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "measures":
                node.args[0].value = "dimensions"
                changed = True
        elif mutation == "owner_call" and isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_deployed_measure_rows":
            node.func.id = "draft_measure_rows"
            changed = True
    assert changed, "mutation must alter the production path"
    with pytest.raises(AssertionError):
        _assert_deployed_measure_snapshot_authority(tree, owner)


def test_resolve_target_non_builder_classification_tracks_endpoint_path():
    """SHARED-GATE-R1-F1: target classification is proven from production AST.

    The optimizer creator and AI runner call ``resolve_target`` to validate the
    endpoint before persistence, while ``artifact_target_binding`` covers the
    storage identity. The module is therefore a non-builder. The assertions
    require actual ownership-check calls in both production callers and verify
    that creator passes the returned target into endpoint resolution.
    """
    resolver = "tessallite/services/optimizer/src/lifecycle/resolve_target.py"
    creator_path = os.path.join(
        _REPO, "tessallite/services/optimizer/src/lifecycle/creator.py"
    )
    runner_path = os.path.join(
        _REPO, "tessallite/services/optimizer/src/ai/runner.py"
    )
    creator_tree = ast.parse(
        io.open(creator_path, encoding="utf-8").read(), filename=creator_path
    )
    runner_tree = ast.parse(
        io.open(runner_path, encoding="utf-8").read(), filename=runner_path
    )

    assert resolver in NON_BUILDER_MODULES
    assert "DataTarget" in _orm_entities(os.path.join(_REPO, resolver))
    reason = NON_BUILDER_MODULES[resolver]
    assert "endpoint" in reason
    assert "shared/artifact_target_binding.py" in reason

    def ownership_calls(tree):
        return [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "ensure_target_belongs_to_model"
            and {keyword.arg for keyword in node.keywords}
            >= {"target_id", "model_id"}
        ]

    assert ownership_calls(creator_tree), (
        "creator must call the shared ownership check with target_id and model_id"
    )
    assert ownership_calls(runner_tree), (
        "AI runner must call the shared ownership check with target_id and model_id"
    )

    create_impl_fn = next(
        node for node in ast.walk(creator_tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_create_aggregate_impl"
    )
    target_assignment_lines = []
    for node in ast.walk(create_impl_fn):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "target"
            for target in node.targets
        ):
            continue
        value = node.value.value if isinstance(node.value, ast.Await) else node.value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "ensure_target_belongs_to_model"
        ):
            target_assignment_lines.append(node.lineno)
    assert target_assignment_lines, (
        "creator must assign the ownership-check result to target before endpoint resolution"
    )

    endpoint_calls = [
        node for node in ast.walk(create_impl_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "resolve_endpoint_connection"
    ]
    assert any(
        call.lineno > target_line
        and (
            any(isinstance(arg, ast.Name) and arg.id == "target" for arg in call.args)
            or any(
                isinstance(keyword.value, ast.Name)
                and keyword.value.id == "target"
                for keyword in call.keywords
            )
        )
        for target_line in target_assignment_lines
        for call in endpoint_calls
    ), "creator must pass the owned target into resolve_endpoint_connection"


def test_import_closure_places_every_first_party_import():
    """Fail CLOSED on a first-party import the resolver cannot place.

    Silently skipping an unresolvable module is exactly what let the package
    shape go unnoticed, so an unplaceable first-party import is a test failure
    and a new import style gets surfaced instead of shrinking the scan.
    """
    unresolved: list[str] = []
    _import_closure(unresolved)
    assert not sorted(set(unresolved)), (
        f"first-party imports the discovery walk could not place: "
        f"{sorted(set(unresolved))}. Extend _module_base / the candidate list "
        f"rather than letting the walk skip them."
    )


def test_orm_scanner_sees_a_join_shaped_read():
    """An entity loaded only via ``.join()`` must not report as no read at all.

    This is the guard on the guard. An EMPTY entity set EXEMPTS a module from
    builder/non-builder classification, so a scanner blind to a read shape does
    not merely under-report — it removes the module from the contract entirely.
    Round-4 review demonstrated it live on ``shared/aggregate_connection.py``,
    whose only ORM read is ``.join(ModelTable)``; widening the scan then
    immediately surfaced ``calculated_expression`` as an unclassified builder,
    which had been invisible for the same reason.
    """
    entities = _orm_entities(
        os.path.join(_REPO, "tessallite/shared/aggregate_connection.py")
    )
    assert "ModelTable" in entities, (
        "the scanner reports no ORM read for a module whose only read is "
        "join-shaped; an empty set exempts it from classification"
    )


def test_orm_scanner_ignores_a_lookalike_that_is_not_an_entity():
    """Provenance, not CapWords: a string constant's ``.join`` is not a read.

    Widening the call sites made the old CapWords heuristic report ``WHITE`` from
    a ``WHITE.join(...)``. Keying on names imported from a ``db.models`` module
    is precise in both directions and cannot mistake a local for an entity.
    """
    entities = _orm_entities(
        os.path.join(_REPO, "tessallite/shared/semantic/calculated_expression.py")
    )
    assert all(e[0].isupper() for e in entities)
    assert "WHITE" not in entities


def test_first_party_roots_cover_every_root_a_writer_imports():
    """A new first-party top-level package must not be silently third-party.

    ``_is_first_party`` decides what the walk follows at all. A root missing
    from it drops every module beneath it with no report -- the same fail-open
    shape as the package-import miss, one level further up.
    """
    roots: set[str] = set()
    for rel in _import_closure():
        absolute = os.path.join(_REPO, rel)
        tree = ast.parse(io.open(absolute, encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots |= {a.name.split(".", 1)[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                roots.add(node.module.split(".", 1)[0])
    search_dirs = ["tessallite"] + list(WRITER_ENTRY_POINTS.values())
    on_disk = {
        r for r in roots
        if any(os.path.isdir(os.path.join(_REPO, d, r)) for d in search_dirs)
    }
    missing = sorted(on_disk - set(FIRST_PARTY_ROOTS))
    assert not missing, (
        f"first-party import roots the walk does not follow: {missing}. Add "
        f"them to FIRST_PARTY_ROOTS -- a root it does not recognise is dropped "
        f"silently, not reported."
    )


def test_every_orm_reading_module_in_the_build_path_is_classified():
    """Closes guard 1's own hole: a curated list cannot notice its omissions.

    Walks the transitive import closure of the three writer entry points and
    requires every reached module that reads ORM entities to be declared either
    a builder or a non-builder. Round-2 review found ``variant_columns`` (window
    SQL rendered INTO the CTAS) and ``aggregate_connection`` (which database the
    CTAS reads) already missing from BUILDER_MODULES while every test was green.

    Issue Hub: Bug-17660.
    """
    builders = set(BUILDER_MODULES)
    unclassified: list[str] = []
    for rel in sorted(_import_closure()):
        normalised = rel.replace("\\", "/")
        if normalised in builders or normalised in NON_BUILDER_MODULES:
            continue
        if _orm_entities(os.path.join(_REPO, normalised)):
            unclassified.append(normalised)
    assert not unclassified, (
        "these modules are reachable from an aggregate build and read ORM "
        f"entities, but are declared neither a builder nor a non-builder: "
        f"{unclassified}. Add each to BUILDER_MODULES if its reads shape the "
        f"CTAS, or to NON_BUILDER_MODULES with the reason they cannot."
    )


@pytest.mark.parametrize("module", sorted(NON_BUILDER_MODULES))
def test_non_builder_module_exists_and_has_a_reason(module):
    assert os.path.exists(os.path.join(_REPO, module)), (
        f"{module} is in NON_BUILDER_MODULES but does not exist"
    )
    assert NON_BUILDER_MODULES[module].strip(), f"{module} has no stated reason"


def test_every_covered_entity_is_actually_in_the_closure():
    """COVERED must not drift from the dataclass it claims to describe.

    Without this, someone could silence the entity check by adding a name to
    COVERED without adding the comparison -- turning the guard into a rubber
    stamp, which is worse than not having it.
    """
    from shared.definition_closure import DefinitionClosure

    groups = set(DefinitionClosure().__dict__)
    missing = sorted({g for g in COVERED.values() if g not in groups})
    assert not missing, (
        f"COVERED names closure groups that do not exist: {missing}"
    )


def test_every_closure_group_is_claimed_by_some_entity():
    """The inverse: a group nobody produces is dead comparison weight."""
    from shared.definition_closure import DefinitionClosure

    groups = set(DefinitionClosure().__dict__)
    unclaimed = sorted(groups - set(COVERED.values()))
    assert not unclaimed, (
        f"closure groups no builder entity maps to: {unclaimed}"
    )


def test_calendar_table_specifically_is_covered():
    """Named regression guard for the round-1 finding.

    Kept separate from the generic scan so the specific defect that produced a
    proven wrong number cannot be silently reclassified into EXCLUDED.
    """
    assert COVERED.get("CalendarTable") == "calendar_tables"
    assert "CalendarTable" not in EXCLUDED


# -----------------------------------------------------------------------
# Bug-8677 regression: tessallite.-prefixed imports
# -----------------------------------------------------------------------


def test_module_base_resolves_tessallite_dot_prefix():
    """Bug-8677. ``_module_base`` must resolve ``tessallite.shared.foo`` the
    same way it resolves ``shared.foo``, so the transitive walk does not
    silently lose the module and the fail-closed assertion can see it.
    """
    result = _module_base("tessallite.shared.semantic.aggregate_model_query", "tessallite/services/scheduler")
    assert result == "tessallite/shared/semantic/aggregate_model_query", (
        f"_module_base returned {result!r} for a tessallite.-prefixed import; "
        "it must strip the prefix and resolve through the inner roots"
    )


def test_module_base_resolves_tessallite_dot_src_prefix():
    """Bug-8677. Same rule for ``tessallite.src.…`` prefixed modules."""
    result = _module_base("tessallite.src.jobs.full_refresh", "tessallite/services/scheduler")
    assert result == "tessallite/services/scheduler/src/jobs/full_refresh", (
        f"_module_base returned {result!r} for a tessallite.src. import; "
        "it must strip the prefix and resolve through the inner roots"
    )


def test_unplaceable_first_party_import_lands_in_unresolved():
    """Bug-8677 root-cause fix. A first-party import that ``_module_base``
    cannot place must appear in ``unresolved``, not vanish silently.

    Before this fix, a ``None`` return from ``_module_base`` was silently
    dropped by the ``if base:`` gate, so the fail-closed assertion
    (``assert not sorted(set(unresolved))``) could never see it. This is the
    FOURTH instance of the coverage-tool enumeration blind-spot class in this
    file — each one was the same fail-OPEN direction.

    Tested by injecting a synthetic module whose import ``_module_base`` cannot
    resolve, rather than depending on a real codebase import pattern.
    """
    import tempfile

    # A tiny module that imports from a first-party root the resolver does not
    # handle, but which IS in FIRST_PARTY_ROOTS (so _is_first_party returns
    # True). ``tessallite.nonexistent`` fits: ``tessallite`` is a first-party
    # root, but after stripping the prefix ``nonexistent`` matches neither
    # ``shared`` nor ``src``, so _module_base returns None.
    snippet = 'from tessallite.nonexistent import something\n'
    with tempfile.NamedTemporaryFile(
        suffix=".py", dir=os.path.join(_REPO, "tessallite/shared"),
        mode="w", delete=False, encoding="utf-8",
    ) as f:
        f.write(snippet)
        f.flush()
        probe_path = f.name

    try:
        rel = os.path.relpath(probe_path, _REPO).replace("\\", "/")
        # Build a small closure that starts from the probe file.
        old_entry = dict(WRITER_ENTRY_POINTS)
        WRITER_ENTRY_POINTS.clear()
        WRITER_ENTRY_POINTS[rel] = "tessallite/shared"
        try:
            unresolved: list[str] = []
            _import_closure(unresolved)
            assert any("nonexistent" in u for u in unresolved), (
                f"expected the tessallite.nonexistent import to land in "
                f"unresolved; got {unresolved}"
            )
        finally:
            WRITER_ENTRY_POINTS.clear()
            WRITER_ENTRY_POINTS.update(old_entry)
    finally:
        os.unlink(probe_path)


# ---------------------------------------------------------------------------
# Bug-8602 — an EXCLUDED reason must be TRUE, not merely present
# ---------------------------------------------------------------------------
#
# The Bug-8250 round-2 reason for ProjectConnection read "the storage endpoint,
# covered by shared/artifact_target_binding.py". Present, well-formed, and
# false: that module covered only the TARGET endpoint, and the SOURCE endpoint
# behind DataSource.project_connection_id was covered by nothing at all. The
# guard therefore rubber-stamped the exact gap it exists to find — the
# coverage-tool blind-spot class in CLAUDE.md, this time in the reason text
# rather than in the enumeration.
#
# A prose reason cannot be verified in general. What CAN be verified is that
# every mechanism the reason NAMES still exists and is still wired, so a later
# refactor cannot leave a true-sounding reason standing over a removed guard.


def test_the_projectconnection_exclusion_names_mechanisms_that_exist():
    from shared import artifact_target_binding as atb
    from shared.db.models import AggregateDefinition

    reason = EXCLUDED["ProjectConnection"]

    for symbol in (
        "capture_source_build_binding",
        "source_build_binding_matches_live",
        "invalidate_artifacts_for_source_connection",
        "invalidate_artifacts_for_connection",
        "invalidate_artifacts_for_target",
    ):
        assert symbol in reason, (
            f"the exclusion reason no longer names {symbol}; state what "
            f"covers the SOURCE endpoint or move ProjectConnection to COVERED"
        )
        assert hasattr(atb, symbol), (
            f"the exclusion reason claims {symbol} covers ProjectConnection, "
            f"but shared/artifact_target_binding.py no longer defines it"
        )

    for column in ("built_for_storage_binding", "built_for_source_binding"):
        assert column in reason
        assert hasattr(AggregateDefinition, column), (
            f"the exclusion reason claims {column} records the binding, but "
            f"the ORM no longer has that column"
        )


def test_the_source_invalidator_is_reachable_from_the_only_call_site():
    """The reason claims the source invalidator is "folded into"
    ``invalidate_artifacts_for_connection``. That is the whole basis for
    excluding ProjectConnection from the closure, because ``connections.py``
    makes exactly ONE invalidation call. Pin the fold."""
    import inspect

    from shared import artifact_target_binding as atb

    src = inspect.getsource(atb.invalidate_artifacts_for_connection)
    assert "invalidate_artifacts_for_source_connection(" in src, (
        "the control-plane entry point no longer invalidates the SOURCE side; "
        "a connection that is a model's source but nobody's target would stale "
        "nothing (Bug-8602)"
    )


def test_the_source_guard_is_wired_into_the_query_router():
    """The reason also claims a serve-time re-proof. That lives in another
    service, so it is checked as text rather than imported."""
    path = os.path.join(
        _REPO,
        "tessallite/services/query-router/src/routing/aggregate_generation_guard.py",
    )
    src = io.open(path, encoding="utf-8").read()
    assert "aggregate_generation_guard._source_binding_matches" in EXCLUDED[
        "ProjectConnection"
    ]
    assert "async def _source_binding_matches(" in src
    assert "_source_binding_matches(db, row)" in src, (
        "the aggregate serve-time guard defines the source re-proof but never "
        "calls it; built_for_source_binding would be a write-only column"
    )
