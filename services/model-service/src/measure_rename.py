"""Transactional propagation for model-owned measure-name consumers."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from copy import deepcopy
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlglot
from sqlglot import exp
from sqlglot.errors import TokenError
from sqlalchemy import select

from shared.db.models import (
    AggregateDefinition,
    Dimension,
    KPI,
    Measure,
    Model,
    ModelAliasMap,
    ModelColumn,
    ModelTable,
    NamedQuery,
    NamedSet,
    ProjectCrossModelRecipe,
    QuantileCoverage,
    SavedQuery,
    ScratchpadMeasure,
)
from shared.deploy_resolver_core import load_deployed_snapshot
from shared.model_snapshot.serialiser import row_to_snapshot_dict
from shared.named_query.star_expansion import exposed_star_fields_by_kind
from shared.recipes.schema import inspect_combine_tree
from shared.schemas.measure_kinds import DERIVATION_CALCULATED
from shared.semantic.calculated_expression import ExpressionValidationError, measure_call_matches, parse_expression
from shared.sqlglot_compat import has_only_one_projection
from src.named_query_validation import NamedQueryValidationError, derive_output_columns, parse_definition

# Keys inside a KPI ``business_definition`` whose STRING value is a bare measure
# NAME (``_compiled.summary_tokens``, built by ``kpi_business_builder._build_summary``).
#
# Bug-9483: this used to be a private copy of three keys while the PRODUCER wrote
# five — ``compare_measures`` also writes ``measure_a_name``/``measure_b_name``.
# Renaming a measure therefore left that (shipped, wizard-reachable) family's
# summary naming a measure that no longer exists. Imported from the producer so
# the two cannot drift again; ``dimension_name`` and ``filter_dimensions`` are
# excluded THERE, where the reason lives.
from src.kpi_business_builder import (
    MEASURE_NAME_SUMMARY_TOKEN_KEYS as _MEASURE_NAME_JSON_KEYS,
)


# ---------------------------------------------------------------------------
# Consumer-type vocabulary
# ---------------------------------------------------------------------------
# The CLOSED set of ``consumer_type`` tokens the rename plan may emit, on either
# the ``rewrites`` or the ``blockers`` path. This is a published API contract:
# ``MeasureRenameImpactItem.consumer_type`` documents exactly this set and the
# rename-confirmation dialog switches on it.
#
# Bug-9394 follow-up (L7-R3): the two paths had drifted. The rewrite recorded the
# model alias map as ``"alias_map"`` while the blocker recorded the SAME consumer
# as ``"model_alias_map"``, and the schema documented only the first — so a client
# that mapped the documented vocabulary to labels rendered an undocumented token
# for a blocker. ``model_alias_map`` is the surviving token: it names the
# ``ModelAliasMap`` ORM entity rather than its ``alias_map`` column, which is what
# every other token in this set does.
#
# Named sets and Named Queries are blockers in the draft rename plan. Save and
# publication can carry a Named Query edit that preserves its output schema.
# Quantile coverage is rewrites-only because the proof is removed.
CONSUMER_TYPE_MEASURE = "measure"
CONSUMER_TYPE_KPI = "kpi"
CONSUMER_TYPE_SAVED_QUERY = "saved_query"
CONSUMER_TYPE_SCRATCHPAD_MEASURE = "scratchpad_measure"
CONSUMER_TYPE_CROSS_MODEL_RECIPE = "cross_model_recipe"
CONSUMER_TYPE_MODEL_ALIAS_MAP = "model_alias_map"
CONSUMER_TYPE_NAMED_SET = "named_set"
CONSUMER_TYPE_NAMED_QUERY = "named_query"
CONSUMER_TYPE_QUANTILE_COVERAGE = "quantile_coverage"

RENAME_CONSUMER_TYPES = frozenset({
    CONSUMER_TYPE_MEASURE,
    CONSUMER_TYPE_KPI,
    CONSUMER_TYPE_SAVED_QUERY,
    CONSUMER_TYPE_SCRATCHPAD_MEASURE,
    CONSUMER_TYPE_CROSS_MODEL_RECIPE,
    CONSUMER_TYPE_MODEL_ALIAS_MAP,
    CONSUMER_TYPE_NAMED_SET,
    CONSUMER_TYPE_NAMED_QUERY,
    CONSUMER_TYPE_QUANTILE_COVERAGE,
})


@dataclass(frozen=True)
class UnsafeRenameReference:
    consumer_type: str
    consumer_id: str
    field: str
    visible_to: str | None = None
    consumer_name: str | None = None


class UnsafeMeasureRename(ValueError):
    def __init__(self, references: list[UnsafeRenameReference]):
        self.references = references
        super().__init__(self.detail_for(None))

    def detail_for(
        self, viewer_identity: str | None, *, visible_saved_queries: frozenset[str] = frozenset(),
    ) -> str:
        """Render exact owned/shared refs and redact another user's artifacts."""
        details: list[str] = []
        redacted_types: set[str] = set()
        for ref in self.references:
            if (ref.visible_to is not None and ref.visible_to != viewer_identity
                    and not (ref.consumer_type == CONSUMER_TYPE_SAVED_QUERY
                             and ref.consumer_id in visible_saved_queries)):
                if ref.consumer_type not in redacted_types:
                    label = (
                        "scratchpad measure"
                        if ref.consumer_type == CONSUMER_TYPE_SCRATCHPAD_MEASURE
                        else "saved query"
                    )
                    details.append(
                        f"a {label} you cannot see refers to this measure and must be "
                        "updated or removed by someone with access"
                    )
                    redacted_types.add(ref.consumer_type)
                continue
            if ref.consumer_type == CONSUMER_TYPE_NAMED_QUERY:
                details.append(
                    f"Named Query {(ref.consumer_name or ref.consumer_id)!r} depends on this measure. "
                    "Edit its definition to remove the reference before renaming."
                )
            else:
                details.append(
                    f"{ref.consumer_type}:{ref.consumer_id}"
                    f"{ref.field if ref.field.startswith('$') else '.' + ref.field}"
                )
        return (
            "Measure rename cannot safely rewrite these model-owned references: "
            + ", ".join(details)
        )


def rewrite_measure_calls(expression: str, names: dict[str, str]) -> tuple[str, bool]:
    """Rewrite exact ``measure('name')`` DSL references in one lexical pass."""
    parts: list[str] = []
    start = 0
    try:
        for match in measure_call_matches(expression):
            new = names.get(match.group("name").strip())
            if new is not None:
                parts.extend((expression[start:match.start("name")], new))
                start = match.end("name")
    except TokenError:
        return expression, False
    if not parts:
        return expression, False
    parts.append(expression[start:])
    return "".join(parts), True


def rewrite_semantic_sql(
    query_text: str,
    names: dict[str, str],
    *,
    scalar: bool = False,
    ambiguous_names: set[str] | None = None,
    preserve_projection_names: bool = False,
    require_unqualified: bool = False,
    model_slug: str | None = None,
    saved_query: bool = False,
    matched_measure_names: set[str] | None = None,
) -> tuple[str, bool]:
    """Rewrite semantic column identifiers using the binder's case-insensitive lookup."""
    sql = f"SELECT {query_text} AS __scratchpad" if scalar else query_text
    statements = [statement for statement in sqlglot.parse(sql, read="postgres") if statement]
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError("Cannot rewrite SQL that does not contain a single query")
    tree = statements[0]
    if scalar:
        if not has_only_one_projection(tree):
            raise ValueError("Cannot rewrite an expression with multiple projections or clauses")
        projection = tree.expressions[0]
        if (
            not isinstance(projection, exp.Alias)
            or projection.alias != "__scratchpad"
            or projection.find(exp.Query)
        ):
            raise ValueError("Cannot rewrite a query inside a scratchpad expression")
        tree = projection.this

    folded_names = {old.lower(): new for old, new in names.items()}
    matches = [
        column for column in tree.find_all(exp.Column)
        if (key := column.name.lower()) in folded_names
        and (column.name != folded_names[key] or (ambiguous_names and key in ambiguous_names))
    ]
    if matches and not scalar and (
        not isinstance(tree, exp.Select)
        or tree.args.get("joins")
        or tree.args.get("with_")
        or any(scope is not tree for scope in tree.find_all(exp.Query))
    ):
        raise ValueError("Cannot safely rewrite a query with multiple relation scopes")
    if matches and model_slug is not None:
        relation = tree.args.get("from_")
        table = relation.this if relation is not None else None
        if not isinstance(table, exp.Table):
            raise ValueError("The query does not have one direct model relation")
        # JDBC exposes Named Query relations in the @ namespace. Their columns
        # belong to the result schema. Its definition is handled separately.
        if saved_query and (isinstance(table.this, exp.Parameter) or table.name.startswith("@")):
            return query_text, False
        if (
            not isinstance(table.this, exp.Identifier)
            or table.db or table.catalog
            or table.name.lower() != model_slug.lower()
            or (table.args.get("alias") and table.args["alias"].columns)
        ):
            raise ValueError("The query does not read directly from the renamed model")
        if saved_query and any(
            column.db or column.catalog
            or (column.table and column.table.lower() != table.alias_or_name.lower())
            for column in matches
        ):
            raise ValueError("A saved query reference has a different relation qualifier")
    if require_unqualified and any(column.table for column in matches):
        raise ValueError("Cannot safely rewrite a qualified measure reference")
    if matches and not scalar:
        # A projection alias can change what an identifier means in another clause.
        aliases = {projection.alias.lower() for projection in tree.expressions if projection.alias}
        projection_columns = {
            id(column) for projection in tree.expressions for column in projection.find_all(exp.Column)
        }
        if saved_query and any(id(column) not in projection_columns for column in matches):
            raise ValueError("Cannot prove the measure identity outside the saved query projection")
        if any(
            id(column) not in projection_columns
            and {column.name.lower(), folded_names[column.name.lower()].lower()} & aliases
            for column in matches
        ):
            raise ValueError("Cannot safely rewrite an output alias reference")
    original_output = (
        derive_output_columns(tree, dimension_types={}, measure_names=set())
        if preserve_projection_names else []
    )
    changed = False
    for column in matches:
        name = column.name.lower()
        new = folded_names[name]
        if ambiguous_names and name in ambiguous_names:
            raise ValueError("The measure name also identifies a dimension")
        if column.name != new:
            if matched_measure_names is not None:
                matched_measure_names.add(name)
            column.set("this", exp.to_identifier(new, quoted=True))
            changed = True
    if scalar:
        # Older scratchpads can contain the measure-name DSL. The parser treats
        # its single-quoted form as a string argument, rather than a column.
        for call in tree.find_all(exp.Anonymous):
            if call.name.lower() != "measure" or len(call.expressions) != 1:
                continue
            argument = call.expressions[0]
            if isinstance(argument, exp.Literal) and argument.is_string:
                key = argument.this.lower()
                new = folded_names.get(key)
                if new is not None and ambiguous_names and key in ambiguous_names:
                    raise ValueError("The measure reference has an ambiguous rename")
                if new is not None and argument.this != new:
                    argument.replace(exp.Literal.string(new))
                    changed = True
    if not changed:
        return query_text, False
    if preserve_projection_names:
        rewritten_output = derive_output_columns(tree, dimension_types={}, measure_names=set())
        for projection, old_field, new_field in zip(
            tree.expressions, original_output, rewritten_output, strict=True,
        ):
            if old_field["name"] != new_field["name"]:
                projection.replace(exp.alias_(projection.copy(), old_field["name"], quoted=True))
    return tree.sql(dialect="postgres", normalize_functions=False), True


def _contains_name(text: str | None, names: set[str]) -> bool:
    if not text:
        return False
    return any(
        re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", text, re.IGNORECASE)
        for name in names
    )


def _named_query_dependencies(definition: str, names: set[str]) -> tuple[bool, bool]:
    """Return explicit references and whether the definition projects a star."""
    try:
        tree = parse_definition(definition)
    except NamedQueryValidationError:
        return _contains_name(definition.replace('""', '"'), names), False
    # A projected star changes the Named Query's output schema when a measure
    # is renamed. COUNT(*) has no such dependency.
    explicit = any(col.name.lower() in names for col in tree.find_all(exp.Column))
    star = any(
        projection.is_star
        for select_node in tree.find_all(exp.Select)
        for projection in select_node.expressions
    )
    return explicit, star


async def _draft_star_measure_ids(db: Any, model_id: UUID) -> set[str]:
    """Read the draft families used by the existing Named Query star expansion."""
    dimensions = (await db.execute(select(Dimension).where(Dimension.model_id == model_id))).scalars().all()
    measures = (await db.execute(select(Measure).where(Measure.model_id == model_id))).scalars().all()
    columns = (await db.execute(
        select(ModelColumn).join(ModelTable, ModelColumn.model_table_id == ModelTable.id)
        .where(ModelTable.model_id == model_id, ModelColumn.is_hidden.is_(True))
    )).scalars().all()
    _, exposed = exposed_star_fields_by_kind({
        "dimensions": [row_to_snapshot_dict(row) for row in dimensions],
        "measures": [row_to_snapshot_dict(row) for row in measures],
        "columns": [row_to_snapshot_dict(row) for row in columns],
    })
    return {str(measure["id"]) for measure in exposed}


class _MeasureSnapshotUnavailable(ValueError):
    pass


async def serving_measure_snapshot(db: Any, model: Model | None) -> dict[str, Any] | None:
    """Read the currently served definition without falling back to draft rows."""
    if model is None:
        return None
    try:
        return await load_deployed_snapshot(
            db, model, family="measures", error_cls=_MeasureSnapshotUnavailable,
        )
    except _MeasureSnapshotUnavailable:
        # A missing or invalid version provides no served names to carry.
        # Allow the modeller to replace it with a valid definition.
        return None


def _rewrite_json(
    value: Any, names: dict[str, str], *, key: str | None = None,
) -> tuple[Any, bool]:
    """Rewrite measure references inside a JSON blob.

    A bare string is replaced ONLY when its KEY is a known measure-name carrier.
    Rewriting any string that merely EQUALS the old name silently corrupted data:
    ``business_definition.filters[i].value`` holds a dimension MEMBER value, so
    renaming a measure ``Retail`` to ``Retail Sales`` rewrote the KPI's
    ``channel = "Retail"`` filter and changed which rows the KPI computes over —
    a wrong number with no error anywhere. ``measure("...")`` DSL calls are still
    rewritten wherever they appear, because those are unambiguous references.
    """
    if isinstance(value, dict):
        changed = False
        out = {}
        for item_key, item in value.items():
            rewritten, item_changed = _rewrite_json(item, names, key=item_key)
            out[item_key] = rewritten
            changed = changed or item_changed
        return out, changed
    if isinstance(value, list):
        changed = False
        out = []
        for item in value:
            # A list inherits its parent key: ``measure_names: [...]`` is still a
            # measure-name carrier, ``filters: [...]`` is still not one.
            rewritten, item_changed = _rewrite_json(item, names, key=key)
            out.append(rewritten)
            changed = changed or item_changed
        return out, changed
    if isinstance(value, str):
        if key in _MEASURE_NAME_JSON_KEYS and value in names:
            return names[value], True
        return rewrite_measure_calls(value, names)
    return value, False


def _json_contains_exact(value: Any, names: set[str]) -> bool:
    if isinstance(value, dict):
        return any(_json_contains_exact(item, names) for item in value.values())
    if isinstance(value, list):
        return any(_json_contains_exact(item, names) for item in value)
    return isinstance(value, str) and value in names


def _rewrite_recipe_consumer(
    recipe: Any,
    model_id: UUID,
    names: dict[str, str],
) -> tuple[list[Any], Any, list[UnsafeRenameReference], bool, bool]:
    """Plan exact, model-scoped recipe rewrites without mutating ORM state."""
    original_steps = getattr(recipe, "steps", None)
    steps = deepcopy(original_steps)
    combine = deepcopy(getattr(recipe, "combine", None))
    unsafe: list[UnsafeRenameReference] = []
    recipe_id = str(recipe.id)
    name_set = set(names)

    if not isinstance(steps, list):
        if _json_contains_exact(steps, name_set):
            unsafe.append(
                UnsafeRenameReference(CONSUMER_TYPE_CROSS_MODEL_RECIPE, recipe_id, "$.steps")
            )
        return steps, combine, unsafe, False, False

    step_name_counts = Counter(
        step.get("name")
        for step in steps
        if isinstance(step, dict)
        and isinstance(step.get("name"), str)
        and step.get("name")
    )
    # One entry per target-model step name. Its value is the set of old names
    # that were actually present in that step's declared measures.
    target_steps: dict[str, set[str]] = {}
    target_step_names: set[str] = set()
    steps_changed = False
    for index, step in enumerate(steps):
        path = f"$.steps[{index}]"
        if not isinstance(step, dict):
            if _json_contains_exact(step, name_set):
                unsafe.append(
                    UnsafeRenameReference(CONSUMER_TYPE_CROSS_MODEL_RECIPE, recipe_id, path)
                )
            continue

        measures = step.get("measures")
        try:
            step_model_id = UUID(str(step.get("model_id")))
        except (TypeError, ValueError, AttributeError):
            if _json_contains_exact(measures, name_set):
                unsafe.append(
                    UnsafeRenameReference(
                        CONSUMER_TYPE_CROSS_MODEL_RECIPE, recipe_id, f"{path}.model_id"
                    )
                )
            continue
        if step_model_id != model_id:
            continue

        step_name = step.get("name")
        if isinstance(step_name, str) and step_name:
            target_step_names.add(step_name)
        if not isinstance(measures, list):
            if _json_contains_exact(measures, name_set):
                unsafe.append(
                    UnsafeRenameReference(
                        CONSUMER_TYPE_CROSS_MODEL_RECIPE, recipe_id, f"{path}.measures"
                    )
                )
            continue

        old_names_present: set[str] = set()
        for measure_index, measure_name in enumerate(measures):
            if not isinstance(measure_name, str):
                if _json_contains_exact(measure_name, name_set):
                    unsafe.append(
                        UnsafeRenameReference(
                            CONSUMER_TYPE_CROSS_MODEL_RECIPE,
                            recipe_id,
                            f"{path}.measures[{measure_index}]",
                        )
                    )
                continue
            replacement = names.get(measure_name)
            if replacement is None:
                continue
            old_names_present.add(measure_name)
            measures[measure_index] = replacement
            steps_changed = True

        if old_names_present:
            if not isinstance(step_name, str) or not step_name:
                unsafe.append(
                    UnsafeRenameReference(
                        CONSUMER_TYPE_CROSS_MODEL_RECIPE, recipe_id, f"{path}.name"
                    )
                )
            else:
                target_steps.setdefault(step_name, set()).update(old_names_present)

    combine_changed = False
    if combine is not None:
        combine_references, combine_issues = inspect_combine_tree(combine)
        for issue in combine_issues:
            if _json_contains_exact(issue.scope, name_set):
                unsafe.append(
                    UnsafeRenameReference(
                        CONSUMER_TYPE_CROSS_MODEL_RECIPE, recipe_id, issue.path
                    )
                )
        for reference in combine_references:
            if (
                reference.step not in target_step_names
                or reference.measure not in names
            ):
                continue
            if step_name_counts[reference.step] != 1:
                unsafe.append(
                    UnsafeRenameReference(
                        CONSUMER_TYPE_CROSS_MODEL_RECIPE,
                        recipe_id,
                        f"{reference.path}.step",
                    )
                )
            elif reference.measure not in target_steps.get(reference.step, set()):
                unsafe.append(
                    UnsafeRenameReference(
                        CONSUMER_TYPE_CROSS_MODEL_RECIPE,
                        recipe_id,
                        f"{reference.path}.measure",
                    )
                )
            else:
                reference.container["measure"] = names[reference.measure]
                combine_changed = True
    return steps, combine, unsafe, steps_changed, combine_changed


def _rewrite_alias_consumer(
    alias_row: Any,
    names: dict[str, str],
) -> tuple[dict[str, Any], list[UnsafeRenameReference], bool]:
    """Plan exact canonical alias-value rewrites; reject malformed values."""
    alias_map = deepcopy(getattr(alias_row, "alias_map", None))
    alias_id = str(alias_row.model_id)
    if not isinstance(alias_map, dict):
        unsafe = (
            [UnsafeRenameReference(CONSUMER_TYPE_MODEL_ALIAS_MAP, alias_id, "$.alias_map")]
            if _json_contains_exact(alias_map, set(names))
            else []
        )
        return alias_map, unsafe, False

    unsafe: list[UnsafeRenameReference] = []
    changed = False
    for phrase, canonical in alias_map.items():
        path = f"$.alias_map[{phrase!r}]"
        if not isinstance(canonical, str):
            if _json_contains_exact(canonical, set(names)):
                unsafe.append(
                    UnsafeRenameReference(CONSUMER_TYPE_MODEL_ALIAS_MAP, alias_id, path)
                )
            continue
        replacement = names.get(canonical)
        if replacement is not None:
            alias_map[phrase] = replacement
            changed = True
    return alias_map, unsafe, changed


@dataclass(frozen=True)
class RenameImpactItem:
    """One consumer a rename touches, in a shape a UI can list."""
    consumer_type: str
    consumer_id: str
    consumer_name: str | None
    field: str
    visible_to: str | None = None


def saved_query_visibility_candidates(
    items: Iterable[RenameImpactItem | UnsafeRenameReference], viewer_identity: str,
) -> set[UUID]:
    return {
        UUID(item.consumer_id) for item in items
        if item.consumer_type == CONSUMER_TYPE_SAVED_QUERY and item.visible_to != viewer_identity
    }


@dataclass(frozen=True)
class MeasureRenamePlan:
    """What a rename WOULD do, computed without mutating anything (Bug-9394).

    ``rewrites`` are consumers the rename rewrites automatically;
    ``blockers`` are references it cannot safely rewrite, each of which makes
    the rename fail with 409. ``safe`` is the single question the confirmation
    dialog needs answered.
    """
    rewrites: list[RenameImpactItem]
    blockers: list[RenameImpactItem]

    @property
    def safe(self) -> bool:
        return not self.blockers

    def for_viewer(
        self, viewer_identity: str, *, visible_saved_queries: frozenset[str] = frozenset(),
    ) -> "MeasureRenamePlan":
        """Hide exact details for another user's personal artifacts.

        Safe rewrites stay invisible. A private blocker keeps ``safe`` false but
        is represented once per consumer type without an id, name, or field.
        """
        def is_visible(item: RenameImpactItem) -> bool:
            return (
                item.visible_to is None or item.visible_to == viewer_identity
                or (item.consumer_type == CONSUMER_TYPE_SAVED_QUERY
                    and item.consumer_id in visible_saved_queries)
            )

        rewrites = [item for item in self.rewrites if is_visible(item)]
        blockers: list[RenameImpactItem] = []
        redacted_types: set[str] = set()
        for item in self.blockers:
            if is_visible(item):
                blockers.append(item)
            elif item.consumer_type not in redacted_types:
                blockers.append(
                    RenameImpactItem(
                        consumer_type=item.consumer_type,
                        consumer_id="",
                        consumer_name=None,
                        field="$private",
                    )
                )
                redacted_types.add(item.consumer_type)
        return MeasureRenamePlan(rewrites=rewrites, blockers=blockers)


def _consumer_name(row: Any) -> str | None:
    return (
        getattr(row, "display_name", None)
        or getattr(row, "name", None)
        or getattr(row, "title", None)
    )


async def plan_measure_renames(
    db: Any,
    model_id: UUID,
    renames: dict[UUID, tuple[str, str]],
    *,
    for_update: bool = True,
) -> tuple[list[tuple[Any, str, Any]], list[Any], list[UnsafeRenameReference], MeasureRenamePlan]:
    """Enumerate every owned consumer of the renamed measures WITHOUT mutating.

    Bug-9394: the confirmation dialog and the rename itself must be answered by
    the SAME enumeration — a preview computed by a second, parallel walk drifts
    from the writer the first time a consumer type is added on one side only.
    ``propagate_measure_renames`` applies this plan; the rename-impact endpoint
    renders it.

    *for_update* locks saved queries and recipes against concurrent edits. The
    applying caller holds the model definition lock, which covers scratchpad
    and Named Query writes. Preview takes neither lock.

    Returns ``(field_updates, coverage_to_invalidate, unsafe, plan)``.
    """
    names = {old: new for old, new in renames.values() if old != new}
    if not names:
        return [], [], [], MeasureRenamePlan(rewrites=[], blockers=[])
    name_set = set(names)

    calc_rows = list((await db.execute(
        select(Measure).where(
            Measure.model_id == model_id,
            Measure.measure_type == DERIVATION_CALCULATED,
        )
    )).scalars().all())
    kpi_rows = list((await db.execute(
        select(KPI).where(KPI.model_id == model_id)
    )).scalars().all())
    saved_query = select(SavedQuery).where(SavedQuery.model_id == model_id)
    if for_update:
        saved_query = saved_query.with_for_update()
    saved_rows = list((await db.execute(saved_query)).scalars().all())
    named_rows = list((await db.execute(
        select(NamedSet).where(NamedSet.model_id == model_id)
    )).scalars().all())
    scratchpad_rows = list((await db.execute(
        select(ScratchpadMeasure).where(ScratchpadMeasure.model_id == model_id)
    )).scalars().all())
    coverage_rows = list((await db.execute(
        select(QuantileCoverage)
        .join(
            AggregateDefinition,
            QuantileCoverage.aggregate_definition_id == AggregateDefinition.id,
        )
        .where(AggregateDefinition.model_id == model_id)
    )).scalars().all())
    recipe_query = (
        select(ProjectCrossModelRecipe)
        .join(Model, ProjectCrossModelRecipe.project_id == Model.project_id)
        .where(Model.id == model_id)
    )
    if for_update:
        recipe_query = recipe_query.with_for_update(of=ProjectCrossModelRecipe)
    recipe_rows = list((await db.execute(recipe_query)).scalars().all())
    alias_rows = list((await db.execute(
        select(ModelAliasMap).where(ModelAliasMap.model_id == model_id)
    )).scalars().all())
    dimension_names = {name.lower() for name in (await db.execute(
        select(Dimension.name).where(Dimension.model_id == model_id)
    )).scalars().all()}
    ambiguous_sql_names = {
        old_name.lower()
        for old_name, new_name in names.items()
        if old_name.lower() in dimension_names or new_name.lower() in dimension_names
    }
    named_query_rows = list((await db.execute(
        select(NamedQuery).where(NamedQuery.model_id == model_id)
    )).scalars().all())

    unsafe: list[UnsafeRenameReference] = []
    field_updates: list[tuple[Any, str, Any]] = []
    coverage_to_invalidate: list[Any] = []
    rewrite_items: list[RenameImpactItem] = []

    def _record(
        consumer_type: str, row: Any, field: str, value: Any, *, visible_to: str | None = None,
    ) -> None:
        """Queue one rewrite AND its impact-preview entry in one place.

        The consumer type is named HERE, where the walk already knows it, so
        the preview cannot mislabel a consumer or silently omit a new one.
        """
        field_updates.append((row, field, value))
        rewrite_items.append(
            RenameImpactItem(
                consumer_type=consumer_type,
                consumer_id=str(getattr(row, "id", "")),
                consumer_name=_consumer_name(row),
                field=field,
                visible_to=visible_to,
            )
        )
    for measure in calc_rows:
        # A calculated measure renamed in the same batch still reads its other
        # renamed operands. Only its own old name is left out: the measure
        # cannot reference itself, and its expression may name a column that
        # shares that name.
        own_old = renames[measure.id][0] if measure.id in renames else None
        operand_names = {old: new for old, new in names.items() if old != own_old}
        if not operand_names:
            continue
        rewritten, changed = rewrite_measure_calls(measure.expression or "", operand_names)
        if not changed and not _contains_name(measure.expression, set(operand_names)):
            continue
        try:
            parse_expression(rewritten)
        except ExpressionValidationError:
            unsafe.append(UnsafeRenameReference(
                CONSUMER_TYPE_MEASURE, str(measure.id), "expression",
                consumer_name=_consumer_name(measure),
            ))
            continue
        if changed:
            _record(CONSUMER_TYPE_MEASURE, measure, "expression", rewritten)

    for kpi in kpi_rows:
        for field in ("expression", "target_expression"):
            value = getattr(kpi, field, None)
            rewritten, changed = rewrite_measure_calls(value or "", names)
            if changed:
                _record(CONSUMER_TYPE_KPI, kpi, field, rewritten)
            elif _contains_name(value, name_set):
                unsafe.append(UnsafeRenameReference(CONSUMER_TYPE_KPI, str(kpi.id), field))
        if _contains_name(getattr(kpi, "status_expression", None), name_set):
            unsafe.append(UnsafeRenameReference(CONSUMER_TYPE_KPI, str(kpi.id), "status_expression"))
        rewritten_json, changed = _rewrite_json(
            getattr(kpi, "business_definition", None), names
        )
        if changed:
            _record(CONSUMER_TYPE_KPI, kpi, "business_definition", rewritten_json)

    def _plan_sql(consumer_type: str, row: Any, field: str, *, scalar: bool = False) -> None:
        value = getattr(row, field)
        # Sharing permits a governed visibility probe. It does not by itself
        # allow a modeller to see the saved item's identity.
        visible_to = str(getattr(row, "created_by", "") or "")
        # Bug-8829: a sqlglot Column carries syntax, not semantic identity.
        # Models may legally contain a measure and dimension with the same
        # name, so blindly renaming every matching Column also renames the
        # grouping/filter dimension. Resolving individual occurrences would
        # require the protected semantic binder; this consumer therefore
        # fails closed on the ambiguous cross-type name and leaves every
        # planned update unapplied.
        try:
            if not scalar and str(row.query_type or "sql").lower() != "sql":
                raise ValueError("The saved query is not SQL")
            rewritten, changed = rewrite_semantic_sql(
                value or "", names, scalar=scalar, ambiguous_names=ambiguous_sql_names,
                model_slug=None if scalar else (model.slug if model is not None else ""),
                saved_query=not scalar,
            )
            if not scalar and changed:
                if model is None or not (
                    model.deployed_version_id or getattr(model, "last_published_version_id", None)
                ):
                    raise ValueError("No published model binding proves the saved reference")
                # The saved query still runs against the old version.
                # Publication checks and applies the rewrite with the pointer.
                return
        except (ValueError, sqlglot.errors.ParseError, sqlglot.errors.TokenError):
            # Quoted identifiers can contain escaped double quotes.
            if _contains_name((value or "").replace('""', '"'), name_set):
                unsafe.append(UnsafeRenameReference(
                    consumer_type, str(row.id), field, visible_to=visible_to,
                    consumer_name=_consumer_name(row),
                ))
        else:
            if changed:
                _record(consumer_type, row, field, rewritten, visible_to=visible_to)

    model = (
        await db.get(Model, model_id, populate_existing=True) if saved_rows or scratchpad_rows else None
    )
    for saved in saved_rows:
        _plan_sql(CONSUMER_TYPE_SAVED_QUERY, saved, "query_text")

    folded_names = {name.lower() for name in name_set}
    star_projects_rename = None
    for named_query in named_query_rows:
        explicit, star = _named_query_dependencies(named_query.definition_sql, folded_names)
        if star and star_projects_rename is None:
            exposed_ids = await _draft_star_measure_ids(db, model_id)
            star_projects_rename = any(
                str(measure_id) in exposed_ids for measure_id, (old, new) in renames.items()
                if old != new
            )
        if explicit or (star and star_projects_rename):
            unsafe.append(UnsafeRenameReference(
                CONSUMER_TYPE_NAMED_QUERY, str(named_query.id), "definition_sql",
                consumer_name=named_query.name,
            ))

    for named_set in named_rows:
        expression_hit = _contains_name(named_set.expression, name_set)
        builder_hit = _contains_name(repr(named_set.builder_definition or {}), name_set)
        if expression_hit or builder_hit:
            unsafe.append(
                UnsafeRenameReference(
                    CONSUMER_TYPE_NAMED_SET,
                    str(named_set.id),
                    "expression" if expression_hit else "builder_definition",
                )
            )

    if scratchpad_rows:
        # Scratchpads bind against the deployed definition. Defer their rewrites
        # until publication, when these measure identities change for readers.
        if model is None or not (
            model.deployed_version_id or getattr(model, "last_published_version_id", None)
        ):
            for scratchpad in scratchpad_rows:
                _plan_sql(CONSUMER_TYPE_SCRATCHPAD_MEASURE, scratchpad, "expression", scalar=True)

    renamed_ids = set(renames)
    for coverage in coverage_rows:
        # Quantile proof fingerprints include the semantic measure name. The
        # physical aggregate remains valid data, but its old proof must not be
        # served under the renamed semantic identity. Deleting the proof row is
        # the established fail-closed invalidation: routing falls back to source
        # until the aggregate is refreshed/rebuilt and the producer writes a new
        # coverage row with the new name/fingerprint.
        if (
            getattr(coverage, "measure_id", None) in renamed_ids
            or getattr(coverage, "semantic_measure_name", None) in names
        ):
            coverage_to_invalidate.append(coverage)

    for recipe in recipe_rows:
        (
            rewritten_steps,
            rewritten_combine,
            recipe_unsafe,
            steps_changed,
            combine_changed,
        ) = _rewrite_recipe_consumer(recipe, model_id, names)
        unsafe.extend(recipe_unsafe)
        if steps_changed:
            _record(CONSUMER_TYPE_CROSS_MODEL_RECIPE, recipe, "steps", rewritten_steps)
        if combine_changed:
            _record(CONSUMER_TYPE_CROSS_MODEL_RECIPE, recipe, "combine", rewritten_combine)

    for alias_row in alias_rows:
        rewritten_aliases, alias_unsafe, changed = _rewrite_alias_consumer(
            alias_row, names
        )
        unsafe.extend(alias_unsafe)
        if changed:
            _record(CONSUMER_TYPE_MODEL_ALIAS_MAP, alias_row, "alias_map", rewritten_aliases)

    plan = MeasureRenamePlan(
        rewrites=rewrite_items + [
            RenameImpactItem(
                consumer_type=CONSUMER_TYPE_QUANTILE_COVERAGE,
                consumer_id=str(getattr(cov, "id", "")),
                consumer_name=getattr(cov, "semantic_measure_name", None),
                field="$invalidated",
            )
            for cov in coverage_to_invalidate
        ],
        blockers=[
            RenameImpactItem(
                consumer_type=ref.consumer_type,
                consumer_id=ref.consumer_id,
                consumer_name=ref.consumer_name,
                field=ref.field,
                visible_to=ref.visible_to,
            )
            for ref in unsafe
        ],
    )
    return field_updates, coverage_to_invalidate, unsafe, plan



async def propagate_measure_renames(
    db: Any,
    model_id: UUID,
    renames: dict[UUID, tuple[str, str]],
) -> None:
    """Rewrite safe owned consumers or fail before the rename commits.

    Stable-ID consumers (variants, pivots, drill-through, persona allowlists,
    KPI target FKs and aggregate columns) require no mutation. Historical query
    logs and immutable deployed snapshots are deliberately not rewritten.
    """
    field_updates, coverage_to_invalidate, unsafe, _plan = (
        await plan_measure_renames(db, model_id, renames, for_update=True)
    )

    if unsafe:
        raise UnsafeMeasureRename(unsafe)

    # Apply only after the complete consumer inventory has proved safe. This
    # prevents a later unsupported reference from leaving earlier ORM rows
    # dirty in the request transaction before the API returns 409.
    for row, field, value in field_updates:
        setattr(row, field, value)
    for coverage in coverage_to_invalidate:
        await db.delete(coverage)
