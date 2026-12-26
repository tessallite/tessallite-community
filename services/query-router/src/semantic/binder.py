"""
Semantic Binder — resolves measure and dimension names in a LogicalQuery
against the semantic model stored in the metadata DB.

Also loads the model's active aggregates with their columns so the matcher
can work without additional DB calls.
"""
from __future__ import annotations

import dataclasses
import logging
import re
import types
from collections import OrderedDict
from dataclasses import replace
from collections.abc import Callable, Mapping
from copy import copy
from typing import Any, Optional

from sqlalchemy import Text, cast, func, inspect, literal, select
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from shared.artifact_version_gate import serving_pair
from shared.aggregate_measure_names import built_measure_names, column_measure_name
from shared.config.bootstrap import system_snapshot_get
from shared.connector_qualify import is_integer_type
from shared.schemas.measure_kinds import (
    default_aggregation,
    UndeclaredMeasureTypeError,
    canonical_measure_type,
    is_calculated,
    is_composite,
    is_derived,
    is_semi_additive,
    is_time_variant,
)
from shared.db.models import (
    AggregateColumn,
    AggregateDefinition,
    AggregateRefreshPolicy,
    Measure,
    Model,
    Persona,
    Project,
)
from src.ir.logical_query import (
    BoundColumnRef,
    BoundDerivedExpression,
    BoundHavingColumns,
    BoundMeasurePredicate,
    BoundQuery,
    DeployedSnapshotUnavailableError,
    ExpressionOccurrence,
    LogicalQuery,
    ModelNotDeployedError,
    SemanticBindingError,
    ScopedNamespaceBindingError,
    UndefinedColumnBindingError,
    UnsupportedMeasurePredicateError,
    bound_dimension_identity,
    bound_dimension_names,
    raw_query_statement,
    retain_raw_query_statement,
)
from src.parsing.sql_parser import (
    GroupByError,
    authored_numeric_filter_fields,
    flatten_identity_derived_table,
    ungrouped_columns_message,
)
from src.rewrite.conditions import is_numeric_col_type
from src.semantic.derived_relabel_binder import ResolvedField, fold_resolved_fields
from src.semantic.snapshot_resolver import (
    ensure_fact_group_execution_supported,
    hierarchy_level_dimensions_from_snapshot,
    resolve_deployed_shape,
    select_fact_group_for_bound_query,
)

logger = logging.getLogger(__name__)

_MEASURE_PREDICATE_AGGREGATIONS = frozenset({
    "sum", "avg", "min", "max", "count", "count_distinct",
})
_MEASURE_PREDICATE_AGG_ALIASES = {"average": "avg"}


class UngroupedColumnError(SemanticBindingError, GroupByError):
    """Bug-9911: a JDBC grouped query projects a bare non-measure column that
    is neither grouped nor aggregated (PostgreSQL strict GROUP BY).

    A ``SemanticBindingError`` so every bind handler refuses it before routing,
    and a ``GroupByError`` so it keeps the parser's refusal type (the execute
    and explain handlers answer it with the typed 400 ``group_by_error`` body;
    JDBC sees 42601 either way).
    """


def _measure_predicate_value_type(
    measure: Any, deployed_shape: Any, effective_aggregation: str,
) -> str | None:
    """The comparison domain for the deployed grouped value."""
    # Bug-11278: count results are numeric regardless of their input type.
    # Numeric comparisons permit fractional thresholds even for whole counts;
    # the dimension renderer's integer-input validation remains unchanged.
    if effective_aggregation in {"count", "count_distinct"}:
        return "NUMERIC"
    data_type = None
    source_column_id = getattr(measure, "source_column_id", None)
    if deployed_shape is not None and source_column_id is not None:
        snapshot_column = (
            getattr(deployed_shape, "columns_by_id", {}) or {}
        ).get(str(source_column_id))
        if snapshot_column:
            data_type = snapshot_column.get("data_type")
    if not data_type:
        for attr in ("data_type", "source_data_type", "physical_type", "column_type"):
            data_type = getattr(measure, attr, None)
            if data_type:
                break
    # Integer-backed grouped values can also be compared with fractions.
    # This domain does not change the aggregate's stored or returned type.
    if effective_aggregation in {"sum", "avg", "min", "max"} and is_integer_type(data_type):
        return "NUMERIC"
    return str(data_type) if data_type else None


def _bind_measure_predicates(
    query: LogicalQuery,
    measures: list[Any],
    deployed_shape: Any,
) -> list[BoundMeasurePredicate]:
    """Bind structured measure predicates and reject unsafe measure families.

    Measure predicates are an explicit identity contract: a display name or a
    missing/duplicate id must never be guessed. The deployed measure supplies
    the effective aggregation; the producer's carried value is informational.
    """
    if not getattr(query, "measure_filters", None):
        return []

    by_id: dict[str, list[Any]] = {}
    for measure in measures:
        measure_id = getattr(measure, "id", None)
        if measure_id is not None:
            by_id.setdefault(str(measure_id), []).append(measure)

    bound: list[BoundMeasurePredicate] = []
    for predicate in query.measure_filters:
        measure_id = str(getattr(predicate, "measure_id", "") or "")
        candidates = by_id.get(measure_id, [])
        if len(candidates) != 1:
            raise UnsupportedMeasurePredicateError(
                f"Measure predicate {measure_id!r} is ambiguous or not present "
                "in the deployed model; use a stable deployed measure id."
            )
        measure = candidates[0]
        measure_name = str(getattr(measure, "name", "") or "")
        declared_type = getattr(measure, "measure_type", None)
        try:
            measure_type = canonical_measure_type(
                {"measure_type": declared_type}, accept_backing_token=False,
            )
        except UndeclaredMeasureTypeError as exc:
            raise UnsupportedMeasurePredicateError(
                f"Measure predicate on {measure_name!r} is unsupported for "
                f"measure_type={declared_type!r}."
            ) from exc
        if is_derived(measure):
            raise UnsupportedMeasurePredicateError(
                f"Measure predicate on {measure_name!r} is unsupported for "
                f"measure_type={measure_type!r}; calculated and composite measures "
                "cannot be filtered by their grouped value."
            )
        if is_semi_additive(measure):
            raise UnsupportedMeasurePredicateError(
                f"Measure predicate on {measure_name!r} is unsupported for "
                f"semi_additive_behavior={measure.semi_additive_behavior!r}."
            )

        effective_aggregation = str(
            getattr(measure, "default_agg", "") or ""
        ).strip().lower()
        effective_aggregation = _MEASURE_PREDICATE_AGG_ALIASES.get(
            effective_aggregation, effective_aggregation,
        )
        if effective_aggregation not in _MEASURE_PREDICATE_AGGREGATIONS:
            raise UnsupportedMeasurePredicateError(
                f"Measure predicate on {measure_name!r} cannot use deployed "
                f"aggregation {effective_aggregation!r}; the aggregation is "
                "unsupported or ambiguous."
            )
        if (
            getattr(measure, "source_column_id", None) is None
            and getattr(measure, "user_defined_attribute_id", None) is None
        ):
            raise UnsupportedMeasurePredicateError(
                f"Measure predicate on {measure_name!r} has no deployed source "
                "column or user-defined attribute identity."
            )
        bound.append(
            BoundMeasurePredicate(
                measure_id=measure_id,
                measure_name=measure_name,
                operator=predicate.operator,
                value=predicate.value,
                effective_aggregation=effective_aggregation,
                value_type=_measure_predicate_value_type(measure, deployed_shape, effective_aggregation),
                like_escape=getattr(predicate, "like_escape", None),
                measure=measure,
            )
        )
    return bound


def _node_from_ast_json(ast_json: Any):
    """Rebuild the sqlglot node from a captured ``ExpressionOccurrence.ast_json``.

    ``ast_json`` is ``node.dump()`` (spec §5.1); ``exp.Expression.load`` round-trips
    it back to a node WITHOUT re-parsing ``raw_query`` (spec §3.1). Returns None on
    any malformed payload (caller falls back to the raw_sql canonicaliser).
    """
    if ast_json is None:
        return None
    try:
        from sqlglot import exp as _exp
        return _exp.Expression.load(ast_json)
    except Exception:
        return None


def _build_bound_derived_expressions(
    occurrences: list[ExpressionOccurrence],
    *,
    model_id: str,
    physical_columns: set[str],
    physical_column_ids: dict[str, str] | None = None,
    deployed_shape: Any = None,
    from_scope_alias_map: dict[str, str] | None = None,
    resolved_fields: dict[str, ResolvedField] | None = None,
) -> list[BoundDerivedExpression]:
    """Build diagnostic BoundDerivedExpression objects (spec §5.1, Phase 1).

    Phase 1 is capture + diagnostics only. This groups the parser's expression
    occurrences by their canonical fingerprint (repeated SELECT/GROUP BY share
    one bound expression but keep their occurrence ids), canonicalises each via
    the ONE shared canonicaliser, and records a ``proof_rejection`` reason when
    the expression is bindable but not acceleratable (e.g. an unknown function).

    Crucially it does NOT influence ``has_passthrough_expressions`` — an ordinary
    function-grain query still source-routes exactly as before. These objects are
    for explain/telemetry until the proof engine (later phases) consumes them.

    Model leaves use the published names and single-column identities of
    this bind. Physical relations use their qualified snapshot columns.
    The unqualified name map is only for callers without a deployed shape.
    """
    if not occurrences:
        return []

    from shared.semantic.derived_expression import canonicalise_ast, canonicalise_sql
    from shared.semantic.derived_grain_reasons import DerivedReasonCode
    from src.semantic.derived_relabel_binder import bind_expression_leaves, retain_resolved_field_ids

    grouped: dict[str, BoundDerivedExpression] = {}
    for occ in occurrences:
        # Spec §3.1: bind from the captured AST node (dump()->load()), NOT a
        # re-parse of raw_query. Fall back to the raw_sql text canonicaliser only
        # when the ast_json cannot be rebuilt (older captures / malformed payload).
        _node = _node_from_ast_json(getattr(occ, "ast_json", None))
        if _node is not None:
            ce = canonicalise_ast(_node, input_dialect=occ.input_dialect)
        else:
            ce = canonicalise_sql(occ.raw_sql, input_dialect=occ.input_dialect)
        if ce is None:
            # Unparseable in isolation — record a stable, non-colliding key so the
            # occurrence still surfaces in diagnostics.
            key = f"raw:{occ.raw_sql}"
            canonical_sql = occ.raw_sql
            fingerprint = key
            inputs: list[BoundColumnRef] = []
            rejection: str | None = DerivedReasonCode.DERIVED_FUNCTION_UNKNOWN.value
        else:
            key = ce.fingerprint
            canonical_sql = ce.canonical_sql
            fingerprint = ce.fingerprint
            # This vocabulary follows the admitted relation. A published
            # name need not occur among the physical column names.
            known_names = {c.lower() for c in physical_columns}
            _id_by_name = physical_column_ids or {}
            if ce.has_unknown_function:
                rejection = DerivedReasonCode.DERIVED_FUNCTION_UNKNOWN.value
            elif physical_columns and any(
                col.lower() not in known_names for col in ce.input_columns
            ):
                rejection = DerivedReasonCode.DERIVED_INPUT_KEY_MISSING.value
            else:
                rejection = None

            # §7.1 stable leaf binding — ALL-OR-NOTHING, and only for an
            # acceleratable expression. Two safety rules the serve path relies on:
            #  (1) An expression the binder itself marked source-only
            #      (``rejection`` set: unknown function, missing input column) must
            #      NOT carry serving lineage — an unknown/volatile function serving
            #      by exact identity would violate the "unknown function ->
            #      source-only" law. Withhold every leaf id in that case.
            #  (2) Partial lineage is forbidden: if ANY leaf name is unresolved
            #      (ambiguous/poisoned name, or absent from the id map), withhold
            #      EVERY leaf id. Otherwise ``build_query_key_requests`` would drop
            #      the empty leaf and present a NON-EMPTY partial lineage set, which
            #      a same-name-derived manifest could match on the partial set (a
            #      cross-relation wrong-number vector). All-or-nothing keeps the
            #      §7.3 cond. 2 comparison whole: the query asserts either the
            #      COMPLETE leaf-id tuple or none at all (empty -> fails closed).
            inputs = None
            # §3.1 preferred path: bind qualifier-aware leaves to stable
            # (table_id, column_id) against the deployed snapshot + parsed FROM
            # scope, ALL-OR-NOTHING. Only for an acceleratable expression (an
            # unknown function / missing input already set ``rejection``).
            if deployed_shape is not None and rejection is None and ce.leaves:
                bound = bind_expression_leaves(
                    ce.leaves,
                    model_id=str(model_id),
                    shape=deployed_shape,
                    alias_map=from_scope_alias_map or {},
                )
                if bound is not None:
                    inputs = bound
                else:
                    # Unresolved/ambiguous/out-of-scope leaf -> withhold ALL
                    # serving lineage: emit leaves with empty column_id so the
                    # §3.4 lineage gate fails closed for this expression.
                    inputs = [
                        BoundColumnRef(
                            model_id=str(model_id), table_id="",
                            column_id="", physical_column=lf.name,
                            logical_name=lf.name,
                        )
                        for lf in ce.leaves
                    ]
            if inputs is None:
                # Fallback (undeployed / seed-v1 / malformed AST): resolve leaf
                # ids by the lowercase name->id map, all-or-nothing.
                _resolved_ids = [_id_by_name.get(col.lower(), "") for col in ce.input_columns]
                # NB the id map is keyed by lowercased name, which folds a quoted
                # "Created_At" and an unquoted created_at together. That is safe here
                # because (1) quoted vs unquoted leaves produce DIFFERENT fingerprints
                # (the fingerprint gate separates them before lineage), and (2) if a
                # model genuinely held both as distinct columns, the shared lowercased
                # key would carry >1 id and be POISONED -> unresolved -> fail closed.
                _bind_ids = (
                    rejection is None
                    and bool(ce.input_columns)
                    and all(_resolved_ids)
                )
                inputs = [
                    BoundColumnRef(
                        model_id=str(model_id),
                        table_id="",
                        # Stable ModelColumn id when the whole expression binds cleanly;
                        # "" otherwise -> the §3.4 lineage gate fails closed (no serve),
                        # never a wrong-column serve.
                        column_id=(cid if _bind_ids else ""),
                        physical_column=col,
                        logical_name=col if col.lower() in known_names else None,
                    )
                    for col, cid in zip(ce.input_columns, _resolved_ids)
                ]

            inputs = retain_resolved_field_ids(
                inputs, ce.leaves,
                fields=resolved_fields or {},
                semantic_qualifiers={
                    alias for alias, target in (from_scope_alias_map or {}).items()
                    if target == str(model_id)
                },
                unqualified_semantic="" not in (from_scope_alias_map or {}).values(),
            )

        existing = grouped.get(key)
        if existing is not None:
            existing.occurrence_ids.append(occ.occurrence_id)
            existing.supported_roles.add(occ.role)
            continue

        grouped[key] = BoundDerivedExpression(
            occurrence_ids=[occ.occurrence_id],
            model_id=str(model_id),
            canonical_sql=canonical_sql,
            expression_fingerprint=fingerprint,
            inputs=inputs,
            supported_roles={occ.role},
            proof_rejection=rejection,
        )

    return list(grouped.values())


def _select_ordinals_for_name(query: LogicalQuery, names: set[str]) -> tuple[list[int], Optional[str]]:
    """SELECT ordinals (incl. duplicates) that project a bare column in *names*.

    Returns the ordered ordinals and the FIRST explicit alias seen. A projection
    matches when the item is a bare passthrough whose raw column text (qualifier
    stripped, alias stripped) matches one of the published *names*. Used to bind group-key SELECT
    projections including duplicates (spec §3.4).
    """
    exact_names = {n for n in names if n}
    lc_names = {n.lower() for n in exact_names}
    ordinals: list[int] = []
    first_alias: Optional[str] = None
    for idx, expr in enumerate(getattr(query, "select_expressions", []) or []):
        if getattr(expr, "classification", None) != "passthrough":
            continue
        _rt = getattr(expr, "raw_text", None) or ""
        # Case-insensitive ``AS`` strip (a client may write ``as``/``As``); the alias
        # is carried separately on ``expr.alias`` so this only trims the core text.
        _as = _rt.lower().find(" as ")
        raw = (_rt[:_as] if _as != -1 else _rt).strip()
        # Terminal identifier (drop a single table qualifier). A QUOTED terminal is
        # case-SENSITIVE (a quoted "Customer_Name" must not match an unrelated
        # customer_name dimension, Fable R1 #10b); an UNQUOTED terminal case-folds
        # (PostgreSQL identifier folding).
        terminal = raw.rsplit(".", 1)[-1].strip()
        inner = (getattr(expr, "inner_column", None) or "")
        matched = False
        if terminal.startswith('"') and terminal.endswith('"') and terminal.count('"') == 2:
            matched = terminal[1:-1] in exact_names
        else:
            core = terminal.strip('"`').lower()
            matched = core in lc_names or (inner and inner.lower() in lc_names)
        if matched:
            ordinals.append(idx)
            if first_alias is None and getattr(expr, "alias", None):
                first_alias = expr.alias
    return ordinals, first_alias


def _bind_group_key_projections(
    *,
    query: LogicalQuery,
    deployed_shape: Any,
    dimension_map: dict,
    dimension_map_lower: dict,
) -> list:
    """Bind unchanged-PHYSICAL group-key SELECT projections (spec §3.4).

    Returns ``bound_group_key_projections``. Only resolves against a deployed
    snapshot; returns an empty list otherwise. Each bare GROUP BY dimension with
    a stable source column id becomes a PHYSICAL key (``dim:<uuid>``); a bare
    grain without one stays unbound, so the derived request builder fails it
    closed to source. (Bug-10631: the stage-4 attribute relabel was retired; a
    bare dimension is always its own physical key.)
    """
    from src.ir.logical_query import BoundGroupKeyProjection

    projections: list = []
    if deployed_shape is None:
        return projections

    grain_names = list(getattr(query, "grain", None) or [])
    if not grain_names:
        return projections

    # group_ordinal follows the GROUP BY tuple order. The parser puts bare group
    # columns in ``grain``; expression group keys are captured separately as
    # occurrences and are handled by the derived-expression path.
    for group_ordinal, gname in enumerate(grain_names):
        dim = dimension_map.get(gname) or dimension_map_lower.get(gname.lower())
        if dim is None:
            continue
        src_col_id = getattr(dim, "source_column_id", None)
        if src_col_id is None:
            continue
        # Candidate name set for locating the SELECT projections of this key.
        select_ordinals, first_alias = _select_ordinals_for_name(query, {gname, dim.name})
        # An unchanged PHYSICAL group key (spec §2.4/§3.4): dim:<dimension-uuid>
        # keyed by (source_column_id,). The GROUP KEY drives identity — so it is
        # recorded per group ordinal EVEN WHEN UNPROJECTED (a ``GROUP BY region``
        # with region absent from SELECT still contributes its identity to the
        # proof tuple, Fable R1 #9). When projected, each SELECT ordinal also
        # gets a projection so the rewrite emits one output column per ordinal.
        _phys = [
            BoundGroupKeyProjection(
                select_ordinal=so, group_ordinal=group_ordinal,
                kind="PHYSICAL",
                query_dimension_id=str(getattr(dim, "id", "")),
                column_id=str(src_col_id),
                key_id=f"dim:{getattr(dim, 'id', '')}",
                output_alias=first_alias,
            )
            for so in (select_ordinals or [])
        ]
        if not _phys:
            # Unprojected group key: sentinel ordinal -1 carries identity only.
            _phys.append(BoundGroupKeyProjection(
                select_ordinal=-1, group_ordinal=group_ordinal,
                kind="PHYSICAL",
                query_dimension_id=str(getattr(dim, "id", "")),
                column_id=str(src_col_id),
                key_id=f"dim:{getattr(dim, 'id', '')}",
            ))
        projections.extend(_phys)

    # A projection claimed by two group keys cannot safely choose an owner.
    # Return no accelerated proof. The -1 sentinel is an unprojected key.
    _seen_ords: set[int] = set()
    for pj in projections:
        so = pj.select_ordinal
        if so < 0:
            continue
        if so in _seen_ords:
            return []  # multiply-matched ordinal -> fail closed to source
        _seen_ords.add(so)
    return projections


def _group_by_output_aliases(query: LogicalQuery, is_input_name) -> LogicalQuery | None:
    """The query with each GROUP BY output-alias name written as its SELECT
    position, or ``None`` when there is none.

    A candidate is an unqualified GROUP BY name that is not a model column
    (``is_input_name`` on the lower-case name) and names a SELECT expression
    that is neither a plain column nor an aggregate. Fields a caller set on
    the parsed query (anything that differs from a fresh parse of the same
    text) are kept.
    """
    raw = (getattr(query, "raw_query", None) or "").strip()
    if not raw or not getattr(query, "grain", None):
        return None
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

    from src.parsing.sql_parser import logical_query_from_statement

    dialect = getattr(query, "input_dialect", None) or "postgres"
    try:
        tree = raw_query_statement(query)
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
        return None
    if not isinstance(tree, exp.Select) or tree.args.get("group") is None:
        return None
    positions: dict[str, int] = {}
    definitions: dict[str, list[exp.Expression]] = {}
    for index, item in enumerate(tree.expressions):
        if not isinstance(item, exp.Alias) or not item.alias:
            continue
        value = item.this
        while isinstance(value, exp.Paren):
            value = value.this
        definitions.setdefault(item.alias.lower(), []).append(
            normalize_identifiers(value.copy(), dialect=dialect)
        )
        if isinstance(value, exp.Column) or value.find(exp.AggFunc) is not None:
            continue
        positions.setdefault(item.alias.lower(), index + 1)
    original_tree = None
    group = tree.args["group"]
    for key in list(group.expressions):
        if (
            isinstance(key, exp.Column)
            and not key.table
            and key.name.lower() in positions
            and not is_input_name(key.name.lower())
        ):
            # Bug-11262: PostgreSQL permits identical duplicate definitions,
            # but a GROUP BY name cannot pick one of competing output values.
            values = definitions[key.name.lower()]
            if any(value != values[0] for value in values[1:]):
                raise SemanticBindingError(f'GROUP BY "{key.name}" is ambiguous')
            if original_tree is None:
                original_tree = tree.copy()
            key.replace(exp.Literal.number(positions[key.name.lower()]))
    if original_tree is None:
        return None
    # This transformation needs the unbound IR as well as the rewritten
    # statement, to retain the producer's overrides to the parsed shape.
    original = logical_query_from_statement(
        original_tree, raw, query.model_id, protocol=query.protocol, dialect=dialect,
    )
    regrouped = logical_query_from_statement(
        tree, tree.sql(dialect=dialect), query.model_id, protocol=query.protocol, dialect=dialect,
    )
    for field in dataclasses.fields(query):
        if field.name != "raw_query" and getattr(query, field.name) != getattr(original, field.name):
            setattr(regrouped, field.name, getattr(query, field.name))
    return regrouped


async def bind_query_to_model(
    query: LogicalQuery,
    db: AsyncSession,
    *,
    include_hidden: bool = False,
    defer_fact_group_selection: bool = False,
    binding_surface: BoundQuery | None = None,
) -> BoundQuery:
    """
    Resolve the LogicalQuery against the semantic model.

    Raises SemanticBindingError if any measure, dimension, or filter column name
    cannot be resolved. Unresolvable WHERE shapes (OR, EXISTS, subqueries) are
    handled by raw-WHERE preservation in the rewriter, which validates unknown
    column references at rewrite time.

    Phase 2 of the semantic-layer plan: when ``include_hidden`` is False
    (the default, matching the business view), dimensions and measures
    whose cascaded ``is_hidden`` flag is true are excluded from the
    resolved lists. Passing ``include_hidden=True`` (the ``*_technical``
    view) keeps them.

    Bug-11708 (constitution 1.8): with ``include_hidden`` False a query that
    names an explicitly hidden field in any clause is refused with
    ``SemanticBindingError``; the field is queryable only once the modeller
    unhides it. A join key hidden automatically (``hidden_reason == "join"``)
    is curation only: absent from ``SELECT *`` and field lists, valid by
    explicit name. ``include_hidden`` is True only for a scope that holds hidden
    columns (a persona the modeller set to include them, see
    ``persona_gate.persona_includes_hidden``) and for internal namespace
    probes; a request flag never sets it for a user query.

    ``defer_fact_group_selection`` is an internal governed-route seam. The
    default keeps standalone binder callers on the complete-bound-query
    selection path; governed API handlers set it when persona/default-filter
    and request-shape augmentation must run before the same selector.
    """
    # Bug-13087: a source-specific function is not bound by the model (it can
    # run SQL text, read files or change the session), so it is refused for
    # every caller while the setting is on.
    if query.nonstandard_functions:
        from shared.config.bootstrap import system_snapshot_get
        from shared.semantic.standard_sql_functions import SETTING_KEY

        if bool(system_snapshot_get(SETTING_KEY)):
            raise SemanticBindingError(
                "This query calls a function that is not standard SQL ("
                + ", ".join(query.nonstandard_functions)
                + "). Only standard SQL functions are allowed; an administrator "
                "can change this with the 'Standard SQL functions only' setting."
            )
    # Internal persona-surface binds pass the already loaded model and deployed
    # snapshot back into the user bind. This keeps both binds pinned to the same
    # immutable version if deployment changes between the two steps.
    if binding_surface is not None:
        if str(getattr(binding_surface.logical_query, "model_id", "")) != str(query.model_id):
            raise SemanticBindingError("Persona binding surface belongs to another model")
        model = binding_surface.model
    else:
        model = await _load_model(query.model_id, db)
    if model is None:
        raise SemanticBindingError(f"Model {query.model_id} not found")
    # Per F-2: only deployed models accept queries. An undeployed model is
    # metadata-only — BI tools and the gateway should see it as not
    # available (the route handler turns this into HTTP 409).
    if getattr(model, "deployed_version_id", None) is None:
        model_label = getattr(model, "display_name", None) or query.model_id
        raise ModelNotDeployedError(
            f"Model \"{model_label}\" is not deployed; click Deploy in the "
            "Model Builder to make it available to BI tools."
        )

    deployed_shape = (
        binding_surface.deployed_shape
        if binding_surface is not None
        else await resolve_deployed_shape(model, db)
    )

    query, parsed_raw_tree = await bind_model_relations(query, model, deployed_shape, db)
    if parsed_raw_tree is not None:
        # Readers later in this bind reuse the admitted parse of this text.
        retain_raw_query_statement(query, parsed_raw_tree.copy())

    # B15 / F-013-01 / F-013-05 / Bug-7979 (fail-closed gate): when the model
    # is deployed, resolve the semantic SHAPE from the deployed version's
    # immutable snapshot. Draft edits do not leak until the next Deploy.
    # Row security, personas, data-tags, aggregates, pockets stay live.
    # See docs/architecture/architecture_deployed-snapshot-pinning.md.
    #
    # FAIL-CLOSED (Bug-7979): a DEPLOYED model whose snapshot is unusable
    # (missing version row, non-dict, empty shape) must NOT fall back to
    # live/draft metadata. That would expose unpublished field edits to BI
    # clients. Raise DeployedSnapshotUnavailableError (-> HTTP 409) so the
    # operator knows the deployment needs repair (re-deploy / migrate legacy
    # placeholders). Live metadata is the authority ONLY for genuinely
    # undeployed models (no deployed_version_id).

    # F-013-05 / Bug-7979 fail-closed check: if the model HAS a deploy pointer
    # but resolve_deployed_shape returned None (missing/corrupt/empty snapshot),
    # it must NOT fall back to live/draft metadata — that leaks unpublished
    # edits to BI clients. Raise DeployedSnapshotUnavailableError (-> HTTP 409).
    # Live metadata is the authority ONLY for genuinely undeployed models.
    if deployed_shape is None and getattr(model, "deployed_version_id", None) is not None:
        model_label = getattr(model, "display_name", None) or query.model_id
        raise DeployedSnapshotUnavailableError(
            f"Model \"{model_label}\" is deployed but its deployed snapshot is "
            "unavailable or corrupt. Re-deploy the model to repair, or contact "
            "an administrator. Query serving is suspended until the deployment "
            "is restored."
        )
    # Bug-9599: from here on ``deployed_shape`` is never None. An undeployed
    # model was refused above (409) and a deployed one with an unusable
    # snapshot just raised a conflict, so no live/draft metadata path remains.

    ensure_fact_group_execution_supported(
        deployed_shape,
        model_label=getattr(model, "display_name", None) or query.model_id,
        logical_query=query,
        allow_unselected=True,
        # A composition child arrives with its group preselected; routing
        # serves a multi-fact group through the exact linked-fact source
        # SQL (``route_query`` / ``selected_group_requires_exact_grain``).
        allow_exact_source=True,
    )

    measures = list(deployed_shape.measures)
    dimensions = list(deployed_shape.dimensions)
    hierarchy_levels = hierarchy_level_dimensions_from_snapshot(deployed_shape)
    has_ordinary_having = bool(query.having_raw and not query.has_complex_sql)
    having_input_names: set[str] = set()
    having_input_names_exact: set[str] = set()
    if has_ordinary_having:
        # Reserve model input names during alias lookup, including names that
        # the caller's prepared namespace may withhold. Only the scoped
        # resolver below can bind these names to fields.
        having_input_names_exact.update(
            field.name for field in (*measures, *dimensions, *hierarchy_levels)
        )
        having_input_names_exact.update(
            dimension["name"] for dimension in deployed_shape.conformed_dimensions
            if dimension.get("name")
        )
        having_input_names = {name.lower() for name in having_input_names_exact}

    expanded_projection_pruned = False
    expanded_projection_validation_query = query
    if binding_surface is not None:
        # The existing persona and CLS owners have already narrowed this
        # internal star surface. Resolve user-supplied names only against those
        # approved semantic identities; keep the complete deployed shape below
        # for private policy and calculated-object backing.
        allowed_measure_ids = {
            str(getattr(m, "id")) for m in binding_surface.resolved_measures
            if getattr(m, "id", None) is not None
        }
        allowed_dimension_ids = {
            str(getattr(d, "id")) for d in binding_surface.resolved_dimensions
            if getattr(d, "id", None) is not None
        }
        measures = [
            m for m in measures
            if getattr(m, "id", None) is not None
            and str(m.id) in allowed_measure_ids
        ]
        dimensions = [
            d for d in dimensions
            if getattr(d, "id", None) is not None
            and str(d.id) in allowed_dimension_ids
        ]
        hierarchy_levels = [
            d for d in hierarchy_levels
            if getattr(d, "id", None) is not None
            and str(d.id) in allowed_dimension_ids
        ]

        if getattr(query, "star_expanded", False):
            # Named Query expansion is a trusted server-generated projection,
            # not a client naming every emitted field. Prune those generated
            # projection references to the already owner-narrowed surface
            # before the normal binder resolves any names. Other clauses stay
            # untouched and are checked below against the same surface.
            allowed_projection_names = {
                str(getattr(field, "name", "")).lower()
                for field in [
                    *binding_surface.resolved_dimensions,
                    *binding_surface.resolved_measures,
                ]
                if getattr(field, "name", None)
            }
            try:
                from sqlglot import exp as _exp

                projection_ast = raw_query_statement(query)
                root_select = (
                    projection_ast
                    if isinstance(projection_ast, _exp.Select)
                    else projection_ast.find(_exp.Select)
                )
                if root_select is None:
                    raise ValueError("missing SELECT projection")
                original_projections = list(root_select.expressions or [])
                projection_names: list[str] = []
                for projection in original_projections:
                    if not isinstance(projection, _exp.Column) or projection.table:
                        raise ValueError("projection is not a generated model field")
                    projection_names.append(str(projection.name or ""))
                if (
                    not original_projections
                    or len(query.select_expressions or []) != len(original_projections)
                    or any(
                        getattr(expression, "classification", None) != "passthrough"
                        or not getattr(expression, "inner_column", None)
                        or getattr(expression, "alias", None)
                        or getattr(expression, "agg_function", None)
                        for expression in (query.select_expressions or [])
                    )
                ):
                    raise ValueError("projection metadata does not match generated fields")
            except Exception as exc:
                raise SemanticBindingError(
                    "Cannot verify the generated model projection for this query."
                ) from exc

            retained_names = {
                name.lower() for name in projection_names
                if name.lower() in allowed_projection_names
            }
            expanded_projection_pruned = len(retained_names) < len(projection_names)
            retained_projection_names = [
                name for name in projection_names if name.lower() in retained_names
            ]
            if not retained_projection_names:
                raise SemanticBindingError(
                    "No generated projection fields are available on the current model surface."
                )

            query.requested_measures = [
                name for name in query.requested_measures
                if name.lower() in retained_names
            ]
            query.requested_dimensions = [
                name for name in query.requested_dimensions
                if name.lower() in retained_names
            ]
            query.select_expressions = [
                expression for expression in query.select_expressions
                if str(expression.inner_column).lower() in retained_names
            ]
            query.ungrouped_bare_columns = [
                name for name in (query.ungrouped_bare_columns or [])
                if str(name).lower() in retained_names
            ]

            # Give the existing scope-aware validator an AST copy whose only
            # changed nodes are the server-generated projection items. WHERE,
            # GROUP BY, HAVING, ORDER BY, FROM, and nested scopes retain their
            # original structure and remain subject to the prepared vocabulary.
            retained_nodes = [
                node for node in original_projections
                if str(node.name or "").lower() in retained_names
            ]
            projection_ast = projection_ast.copy()
            root_select = (
                projection_ast
                if isinstance(projection_ast, _exp.Select)
                else projection_ast.find(_exp.Select)
            )
            root_select.set("expressions", retained_nodes)
            expanded_projection_validation_query = dataclasses.replace(
                query,
                raw_query=projection_ast.sql(
                    dialect=getattr(query, "input_dialect", "postgres") or "postgres"
                ),
                star_expanded=False,
            )

    # Explicit hiding narrows the caller's namespace before any conformed
    # alias is constructed. Only genuine hierarchy levels are independent
    # published fields when their backing code column is explicitly hidden.
    all_dimensions_for_filter = list(dimensions)
    all_measures_for_select = list(measures)
    all_hierarchy_levels_for_select = list(hierarchy_levels)
    hidden_column_ids: set = set()
    hidden_measure_names: set[str] = set()
    explicit_ids: set = set()
    explicit_physical: set[str] = set()
    other_physical: set[str] = set()
    if not include_hidden:
        hidden_column_ids = deployed_shape.hidden_column_ids
        if hidden_column_ids:
            explicit_ids, explicit_physical, other_physical = await _explicitly_hidden_columns(
                deployed_shape, hidden_column_ids,
            )
        all_dimensions_for_filter = [
            d for d in dimensions if not _is_semantic_object_hidden(d, explicit_ids)
        ]
        def _explicitly_hidden_measure(measure: Any) -> bool:
            return bool(getattr(measure, "is_hidden", False)) or _is_semantic_object_hidden(
                measure, explicit_ids,
            )

        all_measures_for_select = [
            m for m in measures if not _explicitly_hidden_measure(m)
        ]
        hidden_measure_names = {
            str(m.name).lower() for m in getattr(deployed_shape, "measures", None) or []
            if _explicitly_hidden_measure(m) and getattr(m, "name", None)
        }

    conformed_names: list[Any] = []
    if getattr(deployed_shape, "conformed_dimensions", None):
        from src.semantic.group_dimensions import conformed_name_dimensions

        # A conformed dimension's name stands for the asked fact group's own
        # dimension. It is built only from the dimensions admitted above, and
        # is a name for explicit use, never part of a star. Unlike a hierarchy
        # level, it cannot republish an explicitly hidden backing dimension.
        conformed_names = conformed_name_dimensions(
            deployed_shape, query, all_measures_for_select, all_dimensions_for_filter,
        )
        hierarchy_levels = [*hierarchy_levels, *conformed_names]
        all_hierarchy_levels_for_select.extend(conformed_names)

    def _physical_names_for(fields: list[Any]) -> set[str]:
        names: set[str] = set()
        columns_by_id = getattr(deployed_shape, "columns_by_id", None) or {}
        for field in fields:
            source_id = getattr(field, "source_column_id", None)
            column = columns_by_id.get(str(source_id)) if source_id is not None else None
            physical_name = (column or {}).get("column_name")
            if physical_name:
                names.add(str(physical_name).lower())
            for attr in ("physical_column", "column_name"):
                physical_name = getattr(field, attr, None)
                if physical_name:
                    names.add(str(physical_name).lower())
        return names

    has_hidden_exclusions = False
    # all_* lists keep fields that are hidden only by curation (a dimension
    # join key the model hid automatically) so they stay valid by explicit
    # name in SELECT and WHERE. Hidden columns stay out of SELECT * and the
    # field lists (the filtered ``dimensions``/``measures`` lists).
    #
    # Bug-11708 (constitution 1.8, owner ruling 2026-10-17): a field the
    # modeller hid explicitly is different. A query that names it is refused
    # for every caller until the modeller unhides it; only a scope that holds
    # hidden columns (``include_hidden``: a persona the modeller set to
    # include them) binds it. It is therefore absent from the all_* lists too;
    # a hierarchy level keyed by such a column is its own published field.
    if not include_hidden:
        if hidden_column_ids or hidden_measure_names:
            has_hidden_exclusions = True
            visible_field_names = {
                str(field.name).lower()
                for field in [*all_dimensions_for_filter, *all_measures_for_select,
                              *all_hierarchy_levels_for_select]
                if getattr(field, "name", None)
            }
            excluded_names = hidden_measure_names - visible_field_names
            if explicit_ids or excluded_names:
                _validate_visible_field_names(
                    expanded_projection_validation_query, model,
                    [*all_dimensions_for_filter, *all_measures_for_select,
                     *all_hierarchy_levels_for_select],
                    explicit_physical, other_physical, deployed_shape,
                    scoped=bool(binding_surface and binding_surface.persona_narrowed_star),
                    ast=(parsed_raw_tree if expanded_projection_validation_query is query else None),
                    skip_root_having=has_ordinary_having,
                    hidden_names=excluded_names,
                )
        dimensions = [d for d in dimensions if not _is_semantic_object_hidden(d, hidden_column_ids)]
        measures = [m for m in measures if not _is_semantic_object_hidden(m, hidden_column_ids)]
        hierarchy_levels = [d for d in hierarchy_levels if not _is_semantic_object_hidden(d, hidden_column_ids)]

    measure_map = {m.name: m for m in measures}
    dimension_map = {d.name: d for d in dimensions}
    for dim in hierarchy_levels:
        # Explicit dimensions win if names collide.
        dimension_map.setdefault(dim.name, dim)
    # F-003-06: case-insensitive fallback maps for SELECT-list resolution.
    # The parser preserves the identifier case sqlglot read (Postgres folds
    # unquoted identifiers to lower-case, but sqlglot does not), so a PG-wire
    # client typing ``SUM(REVENUE)`` against a model measure ``revenue`` must
    # still bind — matching the case-insensitive fallback the FILTER path has
    # always had below. Last writer wins on a case-collision, same as the
    # filter maps; exact-case lookups are tried first so they are unaffected.
    measure_map_lower = {m.name.lower(): m for m in measures}
    dimension_map_lower = {k.lower(): v for k, v in dimension_map.items()}
    # Filter lookup including curation-hidden dimensions (never explicitly
    # hidden ones outside a hidden-columns scope, Bug-11708).
    _all_dim_map_for_filter = {d.name: d for d in all_dimensions_for_filter}
    _all_dim_map_lower_for_filter = {d.name.lower(): d for d in all_dimensions_for_filter}
    # Bug-3592 / Bug-5381: explicit-SELECT fallback maps including
    # curation-hidden fields. SELECT * still uses the filtered lists; only
    # name-based SELECT references fall through to these.
    _all_dim_map_for_select = {d.name: d for d in all_dimensions_for_filter}
    _all_dim_map_lower_for_select = {d.name.lower(): d for d in all_dimensions_for_filter}
    for dim in all_hierarchy_levels_for_select:
        _all_dim_map_for_select.setdefault(dim.name, dim)
        _all_dim_map_lower_for_select.setdefault(dim.name.lower(), dim)
    _all_measure_map_for_select = {m.name: m for m in all_measures_for_select}
    _all_measure_map_lower_for_select = {m.name.lower(): m for m in all_measures_for_select}

    published_names = set(_all_dim_map_for_select) | set(_all_measure_map_for_select)
    published_names_lower = {name.lower() for name in published_names}
    # Backing names are used for the diagnostic only. Resolve field identity
    # exclusively through the published, already-scoped name maps.
    columns_by_id = {str(column_id): column for column_id, column in deployed_shape.columns_by_id.items()}
    source_ids: dict[str, set[str]] = {}
    source_names_exact: set[str] = set()
    for column_id, column in columns_by_id.items():
        if name := column.get("column_name"):
            # A declared table alias copies the canonical column under its own ID.
            # Count both as one source when preparing a replacement hint.
            source_id = str(column.get("alias_of_column_id") or column_id)
            source_ids.setdefault(name.lower(), set()).add(source_id)
            source_names_exact.add(name)
    source_name_keys = source_ids.keys() | (deployed_shape.physical_columns_all or set())
    source_names_exact.update(source_name_keys - source_ids.keys())
    suggested_fields: dict[str, set[str]] = {}
    for field in (*_all_dim_map_for_select.values(), *_all_measure_map_for_select.values()):
        column_id = str(getattr(field, "source_column_id", None))
        column = columns_by_id.get(column_id)
        if column and (name := column.get("column_name")):
            key = name.lower()
            source_id = str(column.get("alias_of_column_id") or column_id)
            if source_ids[key] == {source_id} and key not in explicit_physical:
                suggested_fields.setdefault(key, set()).add(field.name)

    scoped_namespace = bool(binding_surface and binding_surface.persona_narrowed_star)

    def _is_source_name(name: str, exact: bool = False) -> bool:
        key = name.lower()
        if exact:
            return name in source_names_exact and name not in published_names
        return key in source_name_keys and key not in published_names_lower

    def _refuse_source_name(name: str, exact: bool = False) -> None:
        # An explicitly hidden column must receive the same refusal as a name
        # the model does not publish. A source-name hint would confirm it exists.
        if name.lower() in explicit_physical or not _is_source_name(name, exact):
            return
        choices = suggested_fields.get(name.lower(), set())
        if scoped_namespace and not choices:
            # A name outside the persona surface has no discoverable source
            # identity or replacement, even if it exists in the deployment.
            raise ScopedNamespaceBindingError("A requested name is outside the prepared model surface.")
        guidance = (
            f"Use the published field name {next(iter(choices))!r}."
            if len(choices) == 1 else "Use a published field name from the model."
        )
        raise SemanticBindingError(f"Source column name {name!r} is not accepted. {guidance}")

    if source_name_keys:
        validation_query = expanded_projection_validation_query
        validation_tree = parsed_raw_tree if validation_query is query else None
        if (validation_query.raw_query or "").strip():
            from sqlglot import exp

            if validation_tree is None or any(
                _is_source_name(column.name, bool(column.this.args.get("quoted")))
                for column in validation_tree.find_all(exp.Column) if not column.is_star
            ) or any(join.args.get("using") for join in validation_tree.find_all(exp.Join)):
                _validate_complex_sql_columns(
                    validation_query, model, published_names_lower, collect_only=True,
                    ast=validation_tree, check_model_input=_refuse_source_name,
                    # Ordinary HAVING has its own output alias compatibility rules.
                    skip_root_having=has_ordinary_having,
                )
        else:
            for name in _query_read_names(query, model, published_names_lower):
                _refuse_source_name(name)

    if scoped_namespace:
        # Reuse scope-aware containment against the published vocabulary
        # retained by the persona and CLS gates.
        # This covers raw OR/function WHERE, HAVING, ORDER BY, and
        # function-grain leaves before the user query can reach routing.
        if (getattr(query, "raw_query", None) or "").strip():
            try:
                _validate_complex_sql_columns(
                    expanded_projection_validation_query,
                    model,
                    published_names_lower,
                    ast=(parsed_raw_tree if expanded_projection_validation_query is query else None),
                    skip_root_having=bool(query.having_raw and not query.has_complex_sql),
                )
            except SemanticBindingError as exc:
                raise ScopedNamespaceBindingError(
                    "A requested name is outside the prepared model surface."
                ) from exc
        else:
            aliases = {
                str(name).lower()
                for name in (getattr(query, "order_by_alias_names", None) or ())
            }
            aliases.update(
                str(getattr(expr, "alias", "")).lower()
                for expr in (getattr(query, "select_expressions", None) or [])
                if getattr(expr, "alias", None)
            )
            for name, _direction in (getattr(query, "order_by", None) or []):
                if str(name).lower() not in aliases | published_names_lower:
                    raise ScopedNamespaceBindingError(
                        f"Unknown column: {name!r} in model {model.slug!r}"
                    )

    has_ordinary_order = (
        not getattr(query, "has_complex_sql", False)
        and bool(
            getattr(query, "order_by", None)
            or getattr(query, "has_unresolvable_order", False) is True
        )
    )
    def _resolve_column_reference(name: str, exact: bool = False) -> tuple[Any, Any]:
        """The existing SELECT-reference precedence, shared with expression inputs."""
        key = name if exact else name.lower()
        dimension = (
            dimension_map.get(name)
            or (None if exact else dimension_map_lower.get(key))
            or _all_dim_map_for_select.get(name)
            or (None if exact else _all_dim_map_lower_for_select.get(key))
        )
        if dimension is not None:
            return dimension, None
        measure = (
            measure_map.get(name)
            or (None if exact else measure_map_lower.get(key))
            or _all_measure_map_for_select.get(name)
            or (None if exact else _all_measure_map_lower_for_select.get(key))
        )
        return None, measure

    # PostgreSQL GROUP BY prefers a published input to a SELECT output alias.
    _regrouped = _group_by_output_aliases(query, published_names_lower.__contains__)
    if _regrouped is not None:
        return await bind_query_to_model(
            _regrouped, db,
            include_hidden=include_hidden,
            defer_fact_group_selection=defer_fact_group_selection,
            binding_surface=binding_surface,
        )

    async def _select_star_projection() -> tuple[list[Any], list[Any]]:
        """Reuse the ordinary, hidden-filtered model star projection.

        A composite measure (composed from measures of other models) has no
        column of this model's rows; it is answered by the composition engine
        when it is named, and is not part of a row listing (Bug-11193).
        """
        def _star_measures(rows):
            return [
                m for m in rows
                if not is_composite(m)
                and getattr(m, "cross_model_source_measure_id", None) is None
            ]

        # A deployed snapshot is the pinned source of the model's visible
        # star surface, just as it is in the ordinary SELECT * branch.
        return list(dimensions), _star_measures(measures)

    # parse_sql_to_ir intentionally flattens transparent SELECT * wrappers for
    # ordinary routing. A nested projection star with additional projections
    # is not transparent: retain it as passthrough so the model-relation owner
    # can expand the star against the already-bound visible projection. This
    # also keeps the existing persona and CLS complex-query gates in front of
    # source rewriting. Plain top-level SELECT * remains on its normal route.
    nested_model_star = False
    if (
        (query.select_star or getattr(query, "has_complex_sql", False))
        and bool((getattr(query, "raw_query", None) or "").strip())
    ):
        model_names = query.admitted_model_relations
        if model_names:
            from src.rewrite.model_relation import has_nested_model_projection_star

            nested_model_star = has_nested_model_projection_star(
                query.raw_query, model_names,
                getattr(query, "input_dialect", None) or "postgres",
                statement=parsed_raw_tree,
                mixed_only=not getattr(query, "has_complex_sql", False),
            )
            if nested_model_star:
                query.has_complex_sql = True

    # A time comparison used beyond one plain statistic of a flat statement,
    # or a closing balance in a nested one, is completed below the caller's own SQL, which the complex form keeps.
    completes_comparisons = (
        any(is_time_variant(m) or is_semi_additive(m) for m in all_measures_for_select)
        and _uses_nested_comparison(query, _resolve_column_reference)
    )
    if completes_comparisons and not query.has_complex_sql:
        query.has_complex_sql = True
        has_ordinary_having = has_ordinary_order = False

    # Complex SQL (CTEs, derived tables, subqueries, window functions):
    # named projections use passthrough containment; a star still carries the
    # ordinary model projection so the source rewrite can layer it over the
    # persona-visible model relation.
    _complex_sql_physical_columns: set[str] | None = None
    _complex_projection_names: set[str] = set()
    _complex_sql_reads: frozenset[str] | None = None
    # Derived leaves reuse the identities resolved in the published namespace.
    resolved_fields: dict[str, ResolvedField] = {}
    # Ordinary grouping also distinguishes a raw measure from a dimension.
    grouping_dimension_ids: dict[str, tuple[str, bool]] = {}
    bare_measure_inputs: dict[str, Any] = {}
    aggregate_measure_inputs: dict[str, Any] = {}
    aggregated_dimension_inputs: dict[str, Any] = {}
    aggregated_dimensions: list[Any] = []
    ordinary_grain = bool(query.grain) and not (
        query.select_star or query.has_complex_sql or query.has_function_grain
        or query.grouping_sets
    )
    if getattr(query, "has_complex_sql", False):
        if query.select_star or nested_model_star:
            resolved_dimensions, resolved_measures = await _select_star_projection()
        else:
            resolved_dimensions = []
            resolved_measures = []
        # Model inputs inside nested scopes use the same published vocabulary.
        # Query-local CTE and derived outputs are resolved by the scope walk.
        _containment_vocabulary = published_names_lower
        _complex_reads: set[str] = set()
        _complex_projection_names = _validate_complex_sql_columns(
            query, model, _containment_vocabulary, reads=_complex_reads,
            ast=parsed_raw_tree,
        )
        _complex_sql_reads = None if "*" in _complex_reads else frozenset(_complex_reads)
        _complex_sql_physical_columns = set(_containment_vocabulary or set())
    elif query.select_star:
        # CR-002 Finding 6: the same resolver owns ordinary and passthrough
        # stars, so source layering sees the exact model projection that was
        # already filtered for the caller.
        resolved_dimensions, resolved_measures = await _select_star_projection()
    else:
        resolved_measures = []
        for name in query.requested_measures:
            if name == "__row_count":
                resolved_measures.append(types.SimpleNamespace(
                    name="__row_count",
                    default_agg="count",
                    is_additive=True,
                    source_column_id=None
                ))
                continue
            m = measure_map.get(name) or measure_map_lower.get(name.lower())
            if m is None:
                # Bug-5381: fall back to curation-hidden measures for explicit SELECT.
                m = _all_measure_map_for_select.get(name) or _all_measure_map_lower_for_select.get(name.lower())
            if m is None:
                # Column may be a dimension used inside an aggregate function
                # (e.g. COUNT(DISTINCT dim_column)).  Wrap as synthetic measure.
                d = dimension_map.get(name) or dimension_map_lower.get(name.lower())
                if d is None:
                    # Bug-5381: fall back to curation-hidden dimensions.
                    d = _all_dim_map_for_select.get(name) or _all_dim_map_lower_for_select.get(name.lower())
                if d is not None:
                    # Keep the bound input for the invalid-object verdict.
                    # The synthetic measure represents only its query aggregation.
                    aggregated_dimensions.append(d)
                    m = types.SimpleNamespace(
                        id=getattr(d, "id", None),
                        name=name,
                        is_query_only=True,
                        default_agg="count_distinct",
                        is_additive=False,
                        source_column_id=getattr(d, "source_column_id", None),
                        user_defined_attribute_id=getattr(d, "user_defined_attribute_id", None),
                    )
                elif m is None:
                    error_type = (
                        ScopedNamespaceBindingError
                        if (
                            binding_surface is not None
                            and binding_surface.persona_narrowed_star
                        )
                        else UndefinedColumnBindingError
                    )
                    raise error_type(
                        "A requested name is outside the prepared model surface."
                        if (
                            binding_surface is not None
                            and binding_surface.persona_narrowed_star
                        )
                        else f"Unknown column: {name!r} in model {model.slug!r}"
                    )
            resolved_measures.append(m)
            if getattr(m, "is_query_only", False):
                aggregated_dimension_inputs[name] = m
            elif getattr(m, "id", None) is not None:
                aggregate_measure_inputs[name] = m
            if getattr(m, "id", None) is not None:
                resolved_fields[name] = ResolvedField(measure_id=str(m.id))

        resolved_dimensions = []
        seen_dims: set[str] = set()
        seen_dimension_ids: set[tuple[str, bool]] = set()

        # Bug-9740 (audit row A36 / SQL generation rule 4): a bare measure name
        # projected by a GROUPED query means the measure AT ITS ``default_agg``
        # over that grain — exactly what the ``SELECT *`` expansion above
        # already does for the same measure. Resolving it as a raw value column
        # instead emitted ``SELECT dim, <phys_col> ... GROUP BY dim``, which the
        # source database rejects ("must appear in the GROUP BY clause or be
        # used in an aggregate function") and which would be the wrong number
        # even where a source tolerated it. The virtual-dimension shape stays
        # for the UNGROUPED case, where a bare measure legitimately projects its
        # raw value once per fact row — the shape drill-through leaf detail is
        # built on (``drill/semantic_builder.py``, leaf mode emits no GROUP BY).
        #
        # ``ungrouped_bare_columns`` restricts this to TRULY bare select items
        # not already in the grain, so a measure column referenced inside an
        # arithmetic/CASE expression keeps its passthrough rendering, and
        # ``GROUP BY <measure column>`` keeps grouping by the raw column.
        #
        # Bug-11365/Bug-11374: a statement without GROUP BY that asks for a
        # time comparison is a statement over its chosen periods (the periods
        # join the grouping as private keys), so a bare measure in it is the
        # measure at its own aggregation too, as with ``SUM(measure)``.
        def _compares_periods() -> bool:
            candidates = [*resolved_measures, *(
                measure_map.get(name) or measure_map_lower.get(name.lower())
                or _all_measure_map_for_select.get(name)
                or _all_measure_map_lower_for_select.get(name.lower())
                for name in query.requested_dimensions
            )]
            return any(is_time_variant(m) for m in candidates)

        _grouped_query = (
            bool(getattr(query, "grain", None))
            or bool(getattr(query, "explicit_empty_grouping", False))
            or _compares_periods()
        )
        _bare_ungrouped = {
            (c or "").lower()
            for c in (getattr(query, "ungrouped_bare_columns", None) or [])
        }

        def _bare_measure_needs_aggregation(candidate: str) -> bool:
            return _grouped_query and (candidate or "").lower() in _bare_ungrouped

        # Bug-9911: the parser deferred the JDBC strict GROUP BY gate to here
        # because only the binder knows which bare names are measures. A bare
        # ungrouped measure is served at its default_agg above (Bug-9740); any
        # bare ungrouped name that resolves to a non-measure is still refused,
        # with the same PostgreSQL-style message the parser used.
        _group_by_gate_deferred = bool(getattr(query, "group_by_gate_deferred", False))
        _ungrouped_non_measures: list[str] = []

        for name in query.requested_dimensions:
            if name in seen_dims:
                continue
            d, m = _resolve_column_reference(name)
            if m is not None:
                bare_measure_inputs[name] = m
                if (
                    is_calculated(m)
                    or is_time_variant(m)
                    or _bare_measure_needs_aggregation(name)
                ):
                    resolved_measures.append(m)
                    if getattr(m, "id", None) is not None:
                        resolved_fields[name] = ResolvedField(measure_id=str(m.id))
                    seen_dims.add(name)
                    continue
                d = types.SimpleNamespace(
                    id=getattr(m, "id", None),
                    name=m.name if ordinary_grain else name,
                    source_column_id=getattr(m, "source_column_id", None),
                    user_defined_attribute_id=getattr(m, "user_defined_attribute_id", None),
                    is_measure_as_dimension=True,
                )
            if d is None:
                error_type = (
                    ScopedNamespaceBindingError
                    if (
                        binding_surface is not None
                        and binding_surface.persona_narrowed_star
                    )
                    else UndefinedColumnBindingError
                )
                raise error_type(
                    "A requested name is outside the prepared model surface."
                    if (
                        binding_surface is not None
                        and binding_surface.persona_narrowed_star
                    )
                    else f"Unknown column: {name!r} in model {model.slug!r}"
                )
            if _group_by_gate_deferred and _bare_measure_needs_aggregation(name):
                # Bug-9911: reached only by a non-measure (every measure path
                # above ``continue``s for a bare ungrouped name).
                _ungrouped_non_measures.append(name)
            seen_dims.add(name)
            if getattr(d, "id", None) is not None:
                dimension_identity = bound_dimension_identity(d)
                resolved_fields[name] = ResolvedField(dimension_id=dimension_identity[0])
                if ordinary_grain:
                    grouping_dimension_ids[name] = dimension_identity
                    if dimension_identity in seen_dimension_ids:
                        continue
                    seen_dimension_ids.add(dimension_identity)
            resolved_dimensions.append(d)
        if _ungrouped_non_measures:
            raise UngroupedColumnError(
                ungrouped_columns_message(_ungrouped_non_measures)
            )

    resolved_having = None
    if has_ordinary_having:
        query, resolved_having = _bind_having(
            query, parsed_raw_tree, _resolve_column_reference,
            slug=model.slug,
            scoped=bool(binding_surface and binding_surface.persona_narrowed_star),
            refuse_source_name=_refuse_source_name,
            input_names=having_input_names,
            input_names_exact=having_input_names_exact,
        )

    resolved_order = None
    if has_ordinary_order:
        from src.rewrite.source_dependencies import bind_order_clause

        resolved_order = bind_order_clause(
            query,
            resolved_dimensions,
            _resolve_column_reference,
        )

    # Bind filters in the prepared namespace. Curation-hidden fields can be
    # used here, while explicitly hidden fields were refused above.
    _measure_map_lower = {k.lower(): v for k, v in measure_map.items()}
    resolved_filters = []
    filter_fields = []
    authored_filter_bindings = {}
    for f in query.filters:
        name = f.dimension_name
        lower = name.lower()
        dimension = dimension_map.get(name) or dimension_map_lower.get(lower)
        measure = measure_map.get(name) or _measure_map_lower.get(lower)
        hidden_dimension = _all_dim_map_for_filter.get(name) or _all_dim_map_lower_for_filter.get(lower)
        hidden_measure = _all_measure_map_for_select.get(name) or _all_measure_map_lower_for_select.get(lower)
        field = dimension or measure or hidden_dimension or hidden_measure
        if field is not None:
            kind = "dimension" if field is dimension or field is hidden_dimension else "measure"
            filter_fields.append((kind, field))
            authored_filter_bindings[name] = (kind, field)
            # Preserve all predicate attributes, including LIKE escape.
            resolved_filters.append(f if field.name == name else dataclasses.replace(f, dimension_name=field.name))
        elif getattr(query, "has_complex_sql", False):
            # F-003-12: keep unresolved extracted filters only for complex SQL
            # (containment walks those). Unresolvable WHERE + a typo filter
            # must still raise Unknown filter column.
            resolved_filters.append(f)
        elif binding_surface is not None and binding_surface.persona_narrowed_star:
            raise ScopedNamespaceBindingError(
                "A filter name is outside the prepared model surface."
            )
        else:
            raise SemanticBindingError(
                f"Unknown filter column: {f.dimension_name!r} in model {model.slug!r}"
            )

    # Bug-9824: bind measure predicates by stable identity and the deployed
    # measure definition. They intentionally do not enter resolved_filters;
    # source and aggregate renderers consume this separate list as HAVING.
    resolved_measure_filters = _bind_measure_predicates(
        query, all_measures_for_select, deployed_shape,
    )

    # Bug-5488: collect model dimensions referenced ONLY inside an
    # unresolvable WHERE predicate (function-wrapped comparison, OR-compound,
    # etc.). The parser's strict ``_extract_filters`` deliberately produces no
    # ``LogicalFilter`` for such shapes, so a column that appears nowhere else
    # (not in SELECT, ORDER BY, or a representable filter) never reaches the
    # source rewriter's column/table collection — its physical column is not
    # loaded and its table is not joined, so the rewriter emits the bare name
    # and the source DB raises "column does not exist". Walk the raw WHERE AST
    # and record every column whose name resolves to a known model dimension or
    # measure so the rewriter can fold these into its physical-column /
    # join-table set. Restricted to names present in the model maps, so
    # literals, aliases, and function/keyword tokens are never captured.
    where_referenced_dimensions = _collect_where_referenced_fields(
        query,
        dimension_map=dimension_map,
        dimension_map_lower=dimension_map_lower,
        all_dim_map_for_filter=_all_dim_map_for_filter,
        all_dim_map_lower_for_filter=_all_dim_map_lower_for_filter,
    )
    _reject_unknown_unresolvable_where_columns(
        query,
        model=model,
        dimension_map=dimension_map,
        dimension_map_lower=dimension_map_lower,
        measure_map=measure_map,
        measure_map_lower=_measure_map_lower,
        all_dim_map_for_filter=_all_dim_map_for_filter,
        all_dim_map_lower_for_filter=_all_dim_map_lower_for_filter,
        all_measure_map=_all_measure_map_for_select,
        all_measure_map_lower=_all_measure_map_lower_for_select,
    )

    # Strip surrounding SQL identifier quote characters (double-quote or backtick)
    # before comparing raw_text to inner_column. A bare quoted column like
    # "col_name" has raw_text='"col_name"' but inner_column='col_name'; they
    # are the same expression and must NOT force the passthrough rewrite path.
    # Complex expressions (CASE, COALESCE, etc.) contain additional tokens
    # outside/around the quotes (AS, CASE, etc.) so they do NOT match the
    # anchored ``^...$`` regex and continue to trigger passthrough correctly.
    #
    # Bug-6965: the previous regex ``[^"`\s]+`` excluded whitespace, so a
    # quoted semantic name containing spaces (e.g. ``"Net Revenue"``) would NOT
    # match and was misclassified as a passthrough expression.  Semantic names
    # with spaces are valid — the model API accepts them — and they must be
    # resolved to their physical columns, not treated as raw passthrough.  The
    # fix allows any characters inside the matching quote pair, as long as the
    # overall string is a single quoted identifier (anchored start/end).
    _BARE_QUOTED_IDENT = re.compile(r'^["`]([^"`]+)["`]$')

    def _cmp_raw_text(raw_text: str) -> str:
        s = raw_text.lower().strip()
        m = _BARE_QUOTED_IDENT.match(s)
        return m.group(1) if m else s

    _resolved_measure_names = {
        (getattr(measure, "name", None) or "").lower()
        for measure in resolved_measures
        if getattr(measure, "name", None)
    }
    # Include the requested spelling of a measure completed at its default aggregation.
    _completed_bare_spellings = {
        spelling.lower()
        for spelling, measure in bare_measure_inputs.items()
        if any(measure is resolved for resolved in resolved_measures)
    }
    _grouped_bare_measure_names = {
        str(name).lower()
        for name in (getattr(query, "ungrouped_bare_columns", None) or [])
    } & (_resolved_measure_names | _completed_bare_spellings)

    def _is_grouped_bare_measure_item(expr: Any) -> bool:
        """Confirm this selected item is a bare grouped measure occurrence.

        The parser's name inventory and the resolved-measure set establish that
        the name is eligible. Parse the individual projection as well so a
        sibling bare occurrence cannot make CASE/COALESCE over the same name
        look like a bare column.
        """
        inner_column = getattr(expr, "inner_column", None)
        if not inner_column or inner_column.lower() not in _grouped_bare_measure_names:
            return False
        raw_text = getattr(expr, "raw_text", None)
        if not raw_text:
            return False

        try:
            import sqlglot as _sg
            from sqlglot import exp as _exp

            projection = _sg.parse_one(
                raw_text,
                read="postgres",
            )
        except Exception:
            return False

        while isinstance(projection, (_exp.Alias, _exp.Paren)):
            projection = projection.this
        return (
            isinstance(projection, _exp.Column)
            and projection.name.lower() == inner_column.lower()
        )

    has_passthrough = any(
        expr.classification == "passthrough"
        # Composable aggregate expressions (SUM(a)/SUM(b), CASE over SUMs) stay
        # classified passthrough for the source path, but are aggregate-routable
        # — they must NOT force the matcher to bail.
        and not getattr(expr, "composable", False)
        and (
            # inner_column is None → compound aggregate (SUM(a)/SUM(b))
            expr.inner_column is None
            # inner_column is set but raw_text differs → CASE, COALESCE, etc.
            # Strip identifier quoting before comparing so "col" == col. A
            # top-level bare measure with an output alias is still represented
            # in ungrouped_bare_columns; its resolved measure identity lets the
            # grouped source renderer apply the measure's own aggregation.
            or (
                expr.inner_column
                and _cmp_raw_text(expr.raw_text) != expr.inner_column.lower()
                and not _is_grouped_bare_measure_item(expr)
            )
        )
        for expr in getattr(query, "select_expressions", [])
    )
    # Function-based GROUP BY (DATE_TRUNC, EXTRACT in GROUP BY) cannot be
    # reconstructed by the source rewriter — force passthrough with table
    # name substitution.
    # Bug-7359: when ALL function-grain items are recognized DATE_TRUNC
    # expressions (time_period_grains is non-empty), the query MAY be
    # aggregate-eligible. Still set has_passthrough for the SOURCE rewrite
    # path (the source rewriter cannot reconstruct DATE_TRUNC from the IR),
    # but the aggregate matcher will check time_period_grains and may
    # override the passthrough bail to route to an aggregate whose grain
    # covers the underlying date column.
    if getattr(query, "has_function_grain", False):
        has_passthrough = True
    # Complex SQL (CTEs, derived tables, window functions, subqueries in
    # WHERE/SELECT) cannot be safely reconstructed — force passthrough.
    if getattr(query, "has_complex_sql", False):
        has_passthrough = True

    # Preserve the resolved star projection through passthrough. The owner
    # rewrite needs these already-governed fields to build the model relation;
    # clearing them here sent nested stars to a physical anchor SELECT *.

    # Collect any resolved dims/measures that are currently flagged
    # ``is_invalid=True``. The router uses this list to skip the
    # aggregate matcher and fall back to source path, then records a
    # query_fallback alert against each offending object so the
    # modeler sees the query attempt.
    if resolved_having is not None:
        filter_fields.extend(("dimension", field) for field in resolved_having.dimensions.values())
        filter_fields.extend(("measure", field) for field in resolved_having.measures.values())
    sort_fields = []
    if resolved_order is not None:
        sort_fields.extend(("dimension", field) for field in resolved_order.dimensions.values())
        sort_fields.extend(("measure", field) for field in resolved_order.measures.values())
    uses_invalid = list(dict.fromkeys(
        (kind, field.name)
        for kind, field in (
            [("dimension", d) for d in resolved_dimensions]
            + [("dimension", d) for d in aggregated_dimensions]
            + [("measure", m) for m in resolved_measures]
            + [("measure", m) for m in bare_measure_inputs.values()]
            + [("measure", predicate.measure) for predicate in resolved_measure_filters]
            + filter_fields
            + sort_fields
            + [("dimension", dimension_map.get(name) or _all_dim_map_for_filter.get(name))
               for name in sorted(where_referenced_dimensions)]
        )
        if getattr(field, "is_invalid", False)
    ))

    # Cross-model measure detection — same-project cross-model queries not yet resolved
    from src.ir.logical_query import CrossModelNotResolvedError
    for m in resolved_measures:
        _cm_model = getattr(m, "cross_model_source_model_id", None)
        # Bug-6237: a cross-model measure may carry only
        # ``cross_model_source_measure_id`` (the referenced measure) without the
        # model id — e.g. from a partial import. The old guard checked the model
        # id alone, so such a measure slipped through and bound as if it were a
        # local measure, even though it has no local ``source_column_id`` to
        # render. Any cross-model reference metadata (model OR measure) means the
        # measure is unresolvable here; fail loud rather than emit wrong SQL.
        _cm_measure = getattr(m, "cross_model_source_measure_id", None)
        if _cm_model is not None or _cm_measure is not None:
            raise CrossModelNotResolvedError(
                measure_slug=m.name,
                source_model_id=(
                    str(_cm_model) if _cm_model is not None
                    else f"(referenced measure {_cm_measure})"
                ),
            )
    for predicate in resolved_measure_filters:
        predicate_measure = predicate.measure
        _cm_model = getattr(predicate_measure, "cross_model_source_model_id", None)
        _cm_measure = getattr(predicate_measure, "cross_model_source_measure_id", None)
        if _cm_model is not None or _cm_measure is not None:
            raise CrossModelNotResolvedError(
                measure_slug=predicate.measure_name,
                source_model_id=(
                    str(_cm_model) if _cm_model is not None
                    else f"(referenced measure {_cm_measure})"
                ),
            )

    physical_columns: set[str] = set()
    if _complex_sql_physical_columns is not None:
        physical_columns = _complex_sql_physical_columns
    elif query.select_star:
        physical_columns = (
            deployed_shape.physical_columns_all
            if include_hidden
            else deployed_shape.physical_columns_visible
        )

    if (
        binding_surface is not None
        and binding_surface.persona_narrowed_star
        and query.select_star
    ):
        # A narrowed internal surface must force the ordinary explicit star
        # projection and whitelist only its still-visible physical columns.
        star_physical_columns = _physical_names_for([*dimensions, *measures])
        physical_columns = physical_columns & star_physical_columns

    # When hidden columns were excluded and this is a SELECT *, set
    # persona_narrowed_star so the rewriter builds an explicit column
    # projection instead of sending raw SELECT * to the source (which
    # would return hidden physical columns).
    narrowed_star = (query.select_star or getattr(query, "star_expanded", False)) and (
        has_hidden_exclusions
        or expanded_projection_pruned
        or bool(binding_surface and binding_surface.persona_narrowed_star)
    )

    # Bug-5546: resolve each dimension's source-column data type so the
    # synchronous aggregate rewriter can type WHERE literals (the source route
    # resolves this via the same ModelColumn lookup; the aggregate route has no
    # DB session of its own). One query over the referenced source columns.
    # Bug-5546: resolve each dimension's source-column data type so the
    # synchronous aggregate rewriter can type WHERE literals.
    #
    # F-003-05 (Bug-7979 fail-closed): when a deployed shape exists, resolve
    # types from the snapshot's ``columns_by_id`` — NOT from live ``ModelColumn``
    # rows, which can reflect draft edits made after deployment. A draft type
    # change (e.g. text -> integer) would otherwise alter filter literal form
    # before redeployment, breaking stable production query behavior.
    dim_type_by_name: dict[str, str] = {}
    try:
        # Bug-6088: type EVERY dimension that can appear in a WHERE predicate,
        # not just the visible ``dimension_map``. Hidden dimensions are legal
        # in WHERE, so iterate BOTH maps.
        _col_id_to_dims: dict[Any, set[str]] = {}
        for _src_map in (dimension_map, _all_dim_map_for_filter):
            for _name, _d in _src_map.items():
                _cid = getattr(_d, "source_column_id", None)
                if _cid is not None:
                    _col_id_to_dims.setdefault(_cid, set()).add(_name)
        if _col_id_to_dims:
            _column_types: dict[Any, str] = {}
            # Resolve from the immutable deployed snapshot (F-003-05).
            for _cid in _col_id_to_dims:
                _snap_col = deployed_shape.columns_by_id.get(str(_cid))
                if _snap_col:
                    _dt = _snap_col.get("data_type")
                    if _dt:
                        _column_types[_cid] = _dt
            # A backing column may have several logical aliases or levels.
            # Preserve every identity instead of retaining only the last name.
            for _cid, _names in _col_id_to_dims.items():
                if _dt := _column_types.get(_cid):
                    for _name in _names:
                        dim_type_by_name[_name] = _dt
    except Exception:
        dim_type_by_name = {}
    # Bug-10733: a dimension keyed by a user-defined attribute (generated
    # date-hierarchy levels) has no source column; its type is the attribute's
    # declared output type, as the source route reads it (source_sql
    # ``_get_col_type``). Same snapshot-first authority as above.
    try:
        _uda_id_to_dims: dict[str, list[str]] = {}
        for _src_map in (dimension_map, _all_dim_map_for_filter):
            for _name, _d in _src_map.items():
                _uid = getattr(_d, "user_defined_attribute_id", None)
                if (
                    _uid is not None
                    and getattr(_d, "source_column_id", None) is None
                    and _name not in dim_type_by_name
                ):
                    _uda_id_to_dims.setdefault(str(_uid), []).append(_name)
        if _uda_id_to_dims:
            _uda_types: dict[str, str] = {}
            for _row in deployed_shape.user_defined_attribute_rows or []:
                if isinstance(_row, dict) and _row.get("output_data_type"):
                    _uda_types[str(_row.get("id"))] = str(_row["output_data_type"])
            for _uid, _names in _uda_id_to_dims.items():
                _dt = _uda_types.get(_uid)
                if _dt:
                    for _name in _names:
                        dim_type_by_name.setdefault(_name, _dt)
    except Exception:
        pass

    if (
        authored_filter_bindings and parsed_raw_tree is not None
        and not query.has_unresolvable_where and not query.has_complex_sql
    ):
        for name in authored_numeric_filter_fields(parsed_raw_tree):
            binding = authored_filter_bindings.get(name)
            if binding is None:
                continue
            kind, field = binding
            if kind == "dimension":
                data_type = dim_type_by_name.get(field.name)
            else:
                column = deployed_shape.columns_by_id.get(str(getattr(field, "source_column_id", None)), {})
                data_type = column.get("data_type")
            if data_type and not is_numeric_col_type(data_type):
                # Preserve PostgreSQL operator resolution. The member renderer
                # may coerce a number to text, which is also unsuitable as
                # evidence that a pocket contains this query's population.
                query = copy(query)
                query.has_unresolvable_where = True
                break

    _derived_occurrences = getattr(query, "expression_occurrences", []) or []
    _from_scope_alias_map: dict[str, str] = {}
    derived_shape = deployed_shape
    known_inputs = physical_columns
    _physical_column_ids: dict[str, str] = {}
    if query.select_star:
        resolved_fields.update({
            field.name: ResolvedField(dimension_id=str(field.id)) for field in resolved_dimensions
            if getattr(field, "id", None) is not None
        })
        resolved_fields.update({
            field.name: ResolvedField(measure_id=str(field.id)) for field in resolved_measures
            if getattr(field, "id", None) is not None
        })
    if _derived_occurrences:
        from src.semantic.derived_relabel_binder import build_from_scope_alias_map, published_source_id

        try:
            _from_scope_alias_map = build_from_scope_alias_map(
                query, deployed_shape, model_id=str(model.id),
            )
        except Exception:
            _from_scope_alias_map = {}

        # Keep the prepared surface local to this bind. The cached snapshot
        # can serve other personas and other choices of fact group concurrently.
        model_key = str(model.id)
        relations = set(_from_scope_alias_map.values())
        withheld = getattr(binding_surface, "persona_withheld_columns", None) or frozenset()
        # A query-local relation (CTE or derived table) makes a leaf's name
        # undecidable here: it may be an intermediate output. Scope-aware
        # validation has already admitted every read, and such a leaf fails
        # closed in leaf binding, so no name vocabulary applies.
        query_local = "" in relations
        if query_local:
            known_inputs = set()
        elif relations == {model_key}:
            known_inputs = published_names_lower
        elif scoped_namespace:
            known_inputs = _physical_names_for([
                *binding_surface.resolved_measures, *binding_surface.resolved_dimensions,
            ]) | published_names_lower
        elif not known_inputs:
            known_inputs = (deployed_shape.physical_columns_all if include_hidden
                            else deployed_shape.physical_columns_visible)
        if model_key in relations:
            if relations != {model_key} and not query_local:
                known_inputs = known_inputs | published_names_lower
        else:
            _physical_column_ids = {
                name: cid for name, cid in (getattr(deployed_shape, "physical_column_ids", {}) or {}).items()
                if str(cid) not in withheld and (not scoped_namespace or name.lower() in known_inputs)
            }

        # An unshown input (e.g. a sort key) keeps its semantic identity
        # without becoming an output. Physical lineage and semantic identity
        # come from the one admitted resolution, so an explicit reference to
        # a curation-hidden field keeps both, never lineage alone.
        # A projection can use a different case or present a measure as a
        # dimension. The admitted input names own those keys for expressions.
        resolved_fields = {
            name: field for name, field in resolved_fields.items()
            if name.lower() not in published_names_lower
        }
        for name in published_names:
            dimension, measure = _resolve_column_reference(name)
            cid = (published_source_id(dimension, measure, deployed_shape)
                   if model_key in relations else None)
            if getattr(dimension, "id", None) is not None:
                field = ResolvedField(dimension_id=str(dimension.id), column_id=cid)
            elif getattr(measure, "id", None) is not None:
                field = ResolvedField(measure_id=str(measure.id), column_id=cid)
            else:
                field = ResolvedField()
            resolved_fields[name] = field
        resolved_fields = fold_resolved_fields(resolved_fields)
        if model_key in relations or withheld:
            qualified = {
                (model_key, name): field.column_id
                for name, field in resolved_fields.items() if field.column_id
            }
            if relations != {model_key}:
                qualified.update({
                    key: cid for key, cid in deployed_shape.qualified_column_ids.items()
                    if key[0] in relations and key[0] != model_key
                })
            if withheld:
                qualified = {key: cid for key, cid in qualified.items() if str(cid) not in withheld}
            derived_shape = dataclasses.replace(deployed_shape, qualified_column_ids=qualified)
    bound_derived_expressions = _build_bound_derived_expressions(
        _derived_occurrences,
        model_id=str(getattr(model, "id", getattr(query, "model_id", ""))),
        physical_columns=known_inputs,
        physical_column_ids=_physical_column_ids,
        deployed_shape=derived_shape,
        from_scope_alias_map=_from_scope_alias_map,
        resolved_fields=resolved_fields,
    )
    if binding_surface is not None and binding_surface.persona_narrowed_star:
        from shared.semantic.derived_grain_reasons import DerivedReasonCode

        if any(
            expression.proof_rejection
            == DerivedReasonCode.DERIVED_INPUT_KEY_MISSING.value
            for expression in bound_derived_expressions
        ):
            raise ScopedNamespaceBindingError(
                "A derived expression references a column that is not available "
                "on the current model surface."
            )

    # §3.4 group-key binding: bind each bare GROUP BY dimension as an unchanged
    # PHYSICAL key, only when the query has derived-expression work (the only
    # consumer is the derived-grain serving path). Ordinary queries keep [].
    bound_group_key_projections = (
        _bind_group_key_projections(
            query=query,
            deployed_shape=deployed_shape,
            dimension_map=dimension_map,
            dimension_map_lower=dimension_map_lower,
        )
        if _derived_occurrences
        else []
    )

    quantile_requests = _build_quantile_inventory(
        query, resolved_measures, deployed_shape=deployed_shape)

    bound = BoundQuery(
        logical_query=query,
        resolved_having=resolved_having,
        resolved_order=resolved_order,
        model=model,
        resolved_measures=resolved_measures,
        resolved_dimensions=resolved_dimensions,
        resolved_filters=resolved_filters,
        resolved_measure_filters=resolved_measure_filters,
        resolved_filter_dimensions_by_name=_all_dim_map_for_filter,
        deployed_shape=deployed_shape,
        resolved_dimensions_by_name=dimension_map,
        resolved_measures_by_name={m.name: m for m in all_measures_for_select},
        dim_type_by_name=dim_type_by_name,
        has_passthrough_expressions=has_passthrough,
        uses_invalid_objects=uses_invalid,
        persona_narrowed_star=narrowed_star,
        allowed_physical_columns=physical_columns,
        complex_projection_names=_complex_projection_names,
        complex_sql_reads=_complex_sql_reads,
        where_referenced_dimensions=where_referenced_dimensions,
        bound_derived_expressions=bound_derived_expressions,
        quantile_requests=quantile_requests,
        bound_group_key_projections=bound_group_key_projections,
        bare_measure_inputs=bare_measure_inputs,
        aggregate_measure_inputs=aggregate_measure_inputs,
        aggregated_dimension_inputs=aggregated_dimension_inputs,
        resolved_dimension_ids=grouping_dimension_ids,
    )
    if ordinary_grain:
        # Match and render the same bound grain. Raw SQL and SELECT occurrences
        # keep their original spelling, order and output aliases.
        names = bound_dimension_names(bound)
        grain = list(dict.fromkeys(names.get(name, name) for name in query.grain))
        if grain != query.grain:
            bound.logical_query = dataclasses.replace(query, grain=grain)
    if query.has_complex_sql:
        from src.rewrite.model_scope import completed_model_derivation

        bound.completed_model_derivation = (
            completes_comparisons or completed_model_derivation(query, model) is not None
        )
    if not defer_fact_group_selection:
        select_fact_group_for_bound_query(
            bound,
            model_label=getattr(model, "display_name", None) or query.model_id,
        )
        # ``select_fact_group_for_bound_query`` makes the final selected-group
        # guard call after the complete BoundQuery is available.  Keeping that
        # call in one place prevents a future binder path from forgetting the
        # request-specific FactGroup decision.
    if bound.completed_model_derivation:
        bound.binding_surface = dataclasses.replace(
            bound,
            resolved_measures=list(all_measures_for_select),
            resolved_dimensions=[*all_dimensions_for_filter, *all_hierarchy_levels_for_select],
            completed_model_derivation=False,
            binding_surface=None,
        )
    return bound




def _uses_nested_comparison(query: LogicalQuery, resolve: Any) -> bool:
    """Whether the statement reads a time comparison or a closing balance of the
    caller's model where only its finished value can be used: in a nested
    SELECT, a window function, or a calculation inside a function."""
    from src.rewrite.dialects import CANONICAL, dialect_capability

    names = query.admitted_model_relations
    if (not names or not (query.raw_query or "").strip()
            or getattr(query, "raw_query_is_sql", True) is False
            or not dialect_capability(query.input_dialect, CANONICAL)):
        return False
    from sqlglot import exp

    from src.rewrite.comparison_in_statement import FieldKinds, needs_completed_leaves
    from src.rewrite.model_relation import parse_passthrough
    from src.rewrite.model_scope import model_table_ids

    fields = FieldKinds(resolve)
    tree = raw_query_statement(query)
    if not any(fields.is_comparison(column.name) or fields.is_balance(column.name) for column in tree.find_all(exp.Column) if not column.is_star):
        return False
    tree = parse_passthrough(query.raw_query, "postgres", statement=tree)
    return needs_completed_leaves(
        tree, model_table_ids(tree, names), fields, nested=bool(query.has_complex_sql),
    )


def _build_quantile_inventory(
    query: LogicalQuery, resolved_measures: list,
    deployed_shape: object = None,
) -> list:
    """Build the semantic QuantileRequest inventory (spec §4.1/§5.1, I1).

    One request per SELECT ordered-set percentile / MEDIAN item that carries
    ``quantile_meta``. The input is bound to the resolved measure named by the
    item's ``inner_column`` so the request's fingerprint agrees with the
    coverage the materialiser wrote (``build_input_fingerprint``). A SELECT item
    whose measure cannot be resolved yields NO request — the item then has no
    coverage to prove and the matcher routes to source (fail closed); it is
    never silently dropped from a served plan because the matcher requires a
    request for every pNN SELECT column it would read.

    Deliberately SELECT-scoped for the first serving release: HAVING/ORDER/calc
    quantiles already force exact grain and fire the dialect-exactness gate via
    the Phase-0 semantic inventory (router ``_query_uses_percentile`` /
    ``compute_has_non_additive``), and the matcher's coverage branch only serves
    a query whose every pNN SELECT read is proven — so an unresolved HAVING/calc
    quantile cannot produce a wrong serve.
    """
    from shared.quantile_contracts import (
        measure_value_type,
        METHOD_CONTINUOUS,
        ORDER_ASC,
        QuantileRequest,
        ORIGIN_MEASURE_DEFAULT,
        ORIGIN_SELECT,
        build_input_fingerprint,
        measure_value_definition,
        to_fraction,
    )
    from shared.aggregate_quantiles import (
        is_quantile_agg_token,
        quantile_suffix_to_fraction,
    )

    measures_by_name = {getattr(m, "name", None): m for m in (resolved_measures or [])}
    # FIX 2 (same-ID drift): resolve source column names from the deployed
    # snapshot so measure_value_definition can include the physical column
    # name. A ModelColumn that keeps its UUID but changes its column_name
    # produces a different fingerprint -> fail closed.
    _columns_by_id = (
        getattr(deployed_shape, "columns_by_id", None) or {}
    ) if deployed_shape else {}
    _tables_by_id = (
        getattr(deployed_shape, "tables_by_id", None) or {}
    ) if deployed_shape else {}

    def _source_col_info(measure: object) -> tuple[str | None, str | None, str | None]:
        """Return (column_name, table_physical_name, table_source_id) from the deployed shape."""
        scid = getattr(measure, "source_column_id", None)
        if not scid:
            return None, None, None
        col = _columns_by_id.get(str(scid))
        if col is None:
            return None, None, None
        if isinstance(col, dict):
            cname = col.get("column_name")
            mtid = col.get("model_table_id")
        else:
            cname = getattr(col, "column_name", None)
            mtid = getattr(col, "model_table_id", None)
        tphys = None
        tsid = None
        if mtid:
            tbl = _tables_by_id.get(str(mtid))
            if tbl:
                if isinstance(tbl, dict):
                    tphys = tbl.get("physical_name")
                    tsid = tbl.get("source_id")
                else:
                    tphys = getattr(tbl, "physical_name", None)
                    tsid = getattr(tbl, "source_id", None)
        return cname, tphys, tsid

    requests: list = []
    idx = 0
    for expr in getattr(query, "select_expressions", []) or []:
        meta = getattr(expr, "quantile_meta", None)
        if not meta:
            continue
        col = getattr(expr, "inner_column", None)
        if not col:
            continue
        measure = measures_by_name.get(col)
        if measure is None:
            # Unresolved input -> no request; matcher will refuse to serve any
            # pNN read it cannot prove, so this fails closed to source.
            continue
        fraction = to_fraction(meta.get("fraction_text"))
        if fraction is None:
            # Non-Decimal / out-of-range fraction: cannot select coverage.
            continue
        value_type = measure_value_type(measure)
        _cname, _tphys, _tsid = _source_col_info(measure)
        idx += 1
        requests.append(
            QuantileRequest(
                request_id=f"q{idx}",
                semantic_measure_name=getattr(measure, "name", col),
                input_expression_fingerprint=build_input_fingerprint(
                    getattr(measure, "name", col), value_type,
                    value_definition=measure_value_definition(
                        measure, source_column_name=_cname,
                        source_table_physical_name=_tphys,
                        source_table_source_id=str(_tsid) if _tsid else None),
                ),
                fraction=fraction,
                method=meta.get("method") or METHOD_CONTINUOUS,
                order_direction=meta.get("direction") or ORDER_ASC,
                value_type=value_type,
                origin=ORIGIN_SELECT,
                output_alias=getattr(expr, "alias", None),
                measure_id=str(getattr(measure, "id", "")) or None,
                source_syntax=meta.get("source_syntax") or "ordered_set",
            )
        )

    # Measure-default quantile inventory (Fable R2 MEDIUM-1, spec I1/I8). A BARE
    # measure whose ``default_agg`` is a quantile stat (e.g. p90) carries NO
    # percentile syntax and no ``quantile_meta``, so without this it would serve
    # the stored ``m__pNN`` column via the plain (measure, stat) path WITHOUT the
    # coverage proof — contradicting I8 under ``enforce``. Inventory it as a
    # quantile request (origin=measure_default) so the coverage gate applies.
    #
    # Inventory is SEMANTIC, from RESOLVED MEASURES — never from surface syntax
    # (spec I1 reviewer addition). Fable R4 HIGH: keying off select_expressions
    # (R3) fails open on DAX/XMLA, the Excel plugin, and headless REST, which
    # build the LogicalQuery from ``requested_measures`` with NO
    # select_expressions — those queries would then skip the quantile gate
    # entirely and serve a stored pNN column unproven under enforce. Deriving the
    # measure-default inventory from every resolved measure whose ``default_agg``
    # is a quantile stat fails ALL protocols closed (an inventoried request that
    # finds no coverage routes to source; it never causes a wrong serve).
    quantile_measures = [
        measure for measure in measures_by_name.values()
        if getattr(measure, "name", None) and is_quantile_agg_token(
            default_aggregation(measure)
        )
    ]
    if not quantile_measures:
        return requests

    from src.rewrite.calendar_support import _unaggregated_measure_names
    from src.routing.aggregate_matcher import _explicitly_aggregated_measure_names

    projection = types.SimpleNamespace(logical_query=query, resolved_measures=quantile_measures)
    explicit_names = _explicitly_aggregated_measure_names(projection)
    # An explicit aggregation overrides its own occurrence only. Reuse the
    # projection walker that already distinguishes SUM(balance) from balance.
    unaggregated_names = (
        _unaggregated_measure_names(projection)
        if any(measure.name.lower() in explicit_names for measure in quantile_measures)
        else set()
    )
    for measure in quantile_measures:
        name = measure.name
        if name.lower() in explicit_names and name.lower() not in unaggregated_names:
            continue
        token = default_aggregation(measure)
        frac_float = quantile_suffix_to_fraction(token)
        # Legacy ``median`` and the sqlglot function keys map to p50.
        if frac_float is None:
            frac_float = 0.5 if token in {"median", "percentilecont", "percentile_cont"} else None
        fraction = to_fraction(str(frac_float)) if frac_float is not None else None
        if fraction is None:
            continue
        value_type = measure_value_type(measure)
        _cname2, _tphys2, _tsid2 = _source_col_info(measure)
        idx += 1
        requests.append(
            QuantileRequest(
                request_id=f"q{idx}",
                semantic_measure_name=name,
                input_expression_fingerprint=build_input_fingerprint(
                    name, value_type,
                    value_definition=measure_value_definition(
                        measure, source_column_name=_cname2,
                        source_table_physical_name=_tphys2,
                        source_table_source_id=str(_tsid2) if _tsid2 else None),
                ),
                fraction=fraction,
                method=METHOD_CONTINUOUS,  # default_agg quantiles are continuous
                order_direction=ORDER_ASC,
                value_type=value_type,
                origin=ORIGIN_MEASURE_DEFAULT,
                output_alias=None,
                measure_id=str(getattr(measure, "id", "")) or None,
                # A measure-default quantile has no pre-feature ordered-set
                # serving path, BUT it DID serve pre-feature via the plain stat
                # path (that is exactly the I8 hole). Treat it like MEDIAN for the
                # disabled-mode gate: when the feature is off it keeps its
                # pre-existing serving (no regression); when ON it must be proven.
                source_syntax="median",
            )
        )
    return requests


# ---------------------------------------------------------------------------
# Bug-9885: per-model aggregate inventory, loaded once and reused
# ---------------------------------------------------------------------------
#
# ``load_active_aggregates`` / ``load_inactive_aggregates`` return the model's
# WHOLE aggregate inventory: every definition, every column, and the Measure
# behind each column. On a mature model that is thousands of ORM rows, and the
# router asks for it on EVERY query. An unrestricted ``MDSCHEMA_MEMBERS``
# Discover issues one ``/discover/members`` request per dimension (~110 for
# ``modely_technical``), so the same inventory was hydrated ~110 times for one
# user action — measured at ~250 ms of pure Python per request, ~85% of the
# request's CPU, which is what made a cold unrestricted Discover cost ~45 s.
#
# Aggregates are LIVE state, not deployed-snapshot state (see
# ``snapshot_resolver``): a build, refresh, retirement or policy edit changes
# what may serve, and serving a stale inventory is a wrong-numbers risk. So the
# cache is NOT time-bounded. Every call re-reads a cheap identity — one round
# trip that moves whenever an aggregate definition, aggregate column, refresh
# policy or measure of the model changes, or the model is deployed or reverted
# (see ``_aggregate_inventory_identity`` for exactly what it watches and the
# one thing it deliberately does not) — and rehydrates when it differs. A hit
# costs that one query instead of thousands of ORM instances.
#
# The cache is process-local and bounded per replica. It stores only immutable
# value objects, never SQLAlchemy instances, so reuse across requests cannot
# reintroduce Bug-9938's cross-session relationship failure.
#
# Runtime state declaration: the tenant metadata database is the durable
# authority; the cache key is model id (already tenant-scoped); the bound is
# the system aggregate inventory capacity per replica, with least recently
# used eviction; there is no TTL because every load probes the serving
# identity; full and model-local invalidation epochs reject
# in-flight stale publications; and restart or replica loss discards the
# process-local state safely.
@dataclasses.dataclass(frozen=True, slots=True)
class AggregateInventoryMeasure:
    """The only Measure attribute read by aggregate serving: its name."""

    name: str


@dataclasses.dataclass(frozen=True, slots=True)
class AggregateInventoryColumn:
    """Session-free aggregate-column data consumed by matcher/rewrite code."""

    id: Any
    physical_col_name: str
    stat_type: str
    measure: AggregateInventoryMeasure | None


@dataclasses.dataclass(frozen=True, slots=True)
class AggregateInventoryRefreshPolicy:
    """The refresh-policy fields needed by the serve-time overdue gate."""

    cron_expression: str | None
    is_enabled: bool


@dataclasses.dataclass(frozen=True, slots=True)
class AggregateInventoryDefinition:
    """Immutable, session-free projection of a serving aggregate.

    Keep this projection aligned with the attributes read by the aggregate
    matcher, rewriter and hit/miss bookkeeping. In particular, do not add an
    ORM relationship here: the process-global cache must remain safe to share
    across request sessions.
    """

    id: Any
    model_id: Any | None
    target_id: Any | None
    physical_table_name: str
    target_schema: str | None
    status: str
    grain: tuple[str, ...]
    grain_physical_cols: tuple[str, ...] | None
    grain_keys: tuple[Mapping[str, Any], ...] | None
    attribute_edges: tuple[Mapping[str, Any], ...] | None
    passenger_columns: tuple[Mapping[str, Any], ...] | None
    active_refresh_run_id: Any | None
    built_for_version_id: Any | None
    built_for_epoch: int | None
    is_stale: bool
    invalid_reason: str | None
    last_refreshed_at: Any | None
    persona_id: Any | None
    columns: tuple[AggregateInventoryColumn, ...]
    refresh_policy: AggregateInventoryRefreshPolicy | None
    proven_as_of_watermark: str | None = None
    fact_group_id: str | None = None
    source_update_invalidated: bool = False
    built_for_source_binding: Mapping[str, Any] | None = None
    built_for_storage_binding: Mapping[str, Any] | None = None


def _freeze_json_value(value: Any) -> Any:
    """Copy JSONB serving metadata into recursively immutable values."""
    if isinstance(value, Mapping):
        return types.MappingProxyType(
            {key: _freeze_json_value(item) for key, item in value.items()}
        )
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json_value(item) for item in value)
    return value


def _freeze_manifest(value: Any) -> tuple[Mapping[str, Any], ...] | None:
    """Freeze one optional JSONB manifest while preserving a missing value."""
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(
        _freeze_json_value(item)
        for item in value
        if isinstance(item, Mapping)
    )


def _freeze_aggregate_definition(
    definition: AggregateDefinition, built_names: dict[str, str] | None = None,
) -> AggregateInventoryDefinition:
    """Project one eager-loaded ORM graph into immutable serving data."""
    policy = getattr(definition, "refresh_policy", None)
    return AggregateInventoryDefinition(
        fact_group_id=str(definition.fact_group_id) if getattr(definition, "fact_group_id", None) is not None else None,
        id=getattr(definition, "id", None),
        model_id=getattr(definition, "model_id", None),
        target_id=getattr(definition, "target_id", None),
        physical_table_name=getattr(definition, "physical_table_name", "") or "",
        target_schema=getattr(definition, "target_schema", None),
        status=getattr(definition, "status", "") or "",
        grain=tuple(getattr(definition, "grain", None) or ()),
        grain_physical_cols=(
            tuple(getattr(definition, "grain_physical_cols", None))
            if getattr(definition, "grain_physical_cols", None) is not None
            else None
        ),
        grain_keys=_freeze_manifest(getattr(definition, "grain_keys", None)),
        attribute_edges=_freeze_manifest(
            getattr(definition, "attribute_edges", None)
        ),
        passenger_columns=_freeze_manifest(
            getattr(definition, "passenger_columns", None)
        ),
        active_refresh_run_id=getattr(definition, "active_refresh_run_id", None),
        built_for_source_binding=_freeze_json_value(getattr(definition, "built_for_source_binding", None)),
        built_for_storage_binding=_freeze_json_value(getattr(definition, "built_for_storage_binding", None)),
        built_for_version_id=serving_pair(definition)[0],
        built_for_epoch=serving_pair(definition)[1],
        is_stale=bool(getattr(definition, "is_stale", False)),
        source_update_invalidated=(
            getattr(definition, "source_update_was_servable", None) is True
            and getattr(definition, "source_update_epoch", None) is not None
            and getattr(definition, "retired_at", None) is None
        ),
        invalid_reason=getattr(definition, "invalid_reason", None),
        last_refreshed_at=getattr(definition, "last_refreshed_at", None),
        proven_as_of_watermark=getattr(definition, "proven_as_of_watermark", None),
        persona_id=getattr(definition, "persona_id", None),
        columns=tuple(
            AggregateInventoryColumn(
                id=getattr(column, "id", None),
                physical_col_name=getattr(column, "physical_col_name", "") or "",
                stat_type=getattr(column, "stat_type", "") or "",
                measure=(
                    AggregateInventoryMeasure(name=name)
                    if (name := column_measure_name(column, built_names))
                    else None
                ),
            )
            for column in (getattr(definition, "columns", None) or ())
        ),
        refresh_policy=(
            AggregateInventoryRefreshPolicy(
                cron_expression=getattr(policy, "cron_expression", None),
                is_enabled=bool(getattr(policy, "is_enabled", False)),
            )
            if policy is not None
            else None
        ),
    )


_AGG_INVENTORY_CAPACITY_KEY = "query_router.aggregate_inventory_max_models"
_AGG_INVENTORY_CACHE: OrderedDict[
    str,
    tuple[
        int,
        tuple,
        tuple[AggregateInventoryDefinition, ...],
        tuple[AggregateInventoryDefinition, ...],
    ],
] = OrderedDict()
_AGG_INVENTORY_INVALIDATION_EPOCH = 0
_AGG_INVENTORY_MODEL_EPOCHS: OrderedDict[str, int] = OrderedDict()
_AGG_INVENTORY_NEXT_MODEL_EPOCH = 0


def _advance_model_inventory_epoch(key: str) -> int:
    """Advance a bounded model-local invalidation epoch and return it."""
    global _AGG_INVENTORY_NEXT_MODEL_EPOCH
    _AGG_INVENTORY_NEXT_MODEL_EPOCH += 1
    epoch = _AGG_INVENTORY_NEXT_MODEL_EPOCH
    _AGG_INVENTORY_MODEL_EPOCHS[key] = epoch
    _AGG_INVENTORY_MODEL_EPOCHS.move_to_end(key)
    if len(_AGG_INVENTORY_MODEL_EPOCHS) > system_snapshot_get(_AGG_INVENTORY_CAPACITY_KEY):
        _AGG_INVENTORY_MODEL_EPOCHS.popitem(last=False)
    return epoch


def invalidate_aggregate_inventory(model_id: object | None = None) -> None:
    """Invalidate process-local aggregate inventory entries.

    Correctness does not depend on this being called: the identity check below
    already rehydrates whenever the inventory changed. It exists so deploy and
    test boundaries can force a cold load without depending on process history.
    A model-specific eviction preserves unrelated model entries and advances
    that model's epoch so an in-flight load cannot republish its old result; a
    no-argument invalidation clears the replica and advances the full-replica
    epoch used by all in-flight loads.
    """
    global _AGG_INVENTORY_INVALIDATION_EPOCH
    if model_id is None:
        _AGG_INVENTORY_CACHE.clear()
        _AGG_INVENTORY_MODEL_EPOCHS.clear()
        _AGG_INVENTORY_INVALIDATION_EPOCH += 1
    else:
        key = str(model_id)
        _advance_model_inventory_epoch(key)
        _AGG_INVENTORY_CACHE.pop(key, None)


# Bookkeeping columns on ``aggregate_definitions`` that the SERVING path itself
# writes and that say nothing about whether an aggregate may serve: the hit /
# miss EMA counters the router credits after a routed query, and ``updated_at``,
# which those same writes bump. Including them would make the identity below
# move on the router's own telemetry — measured at 16 spurious rehydrations
# across one 123-dimension Discover. Every OTHER column is digested, so a
# column added later is covered by default (more invalidation, never less).
_AGG_BOOKKEEPING_COLUMNS = frozenset({
    "updated_at", "hit_count", "estimated_hit_rate",
})


def _rows_digest(
    table, where, *, include: tuple[str, ...] | None = None,
    exclude: frozenset[str] = frozenset(),
):
    """Digest matching rows in primary-key order, preserving NULL and text boundaries."""
    columns = [table.c[name] for name in include] if include is not None else [
        column for column in table.columns if column.name not in exclude
    ]
    row_text = cast(func.json_build_array(*columns), Text)
    return (
        select(func.md5(func.coalesce(
            func.string_agg(
                row_text,
                aggregate_order_by(literal("\n"), *table.primary_key.columns),
            ),
            "",
        )))
        .select_from(table)
        .where(where)
        .scalar_subquery()
    )


async def _aggregate_inventory_identity(
    model_id: object, db: AsyncSession
) -> tuple:
    """One round trip returning the model's aggregate-inventory identity.

    It changes when a definition or a serving field on its columns, policies
    or measures changes. The router's hit/miss bookkeeping does not move it.
    Deploy and revert change the deployment pointer or epoch.
    """
    agg_ids = (
        select(AggregateDefinition.id)
        .where(AggregateDefinition.model_id == model_id)
        .scalar_subquery()
    )
    ac_w = AggregateColumn.aggregate_definition_id.in_(agg_ids)
    rp_w = AggregateRefreshPolicy.aggregate_definition_id.in_(agg_ids)
    ms_w = Measure.model_id == model_id
    stmt = select(
        # The definitions carry everything that decides whether an aggregate
        # may serve, and are the only rows the serving path writes, so they get
        # the full column-by-column digest. 84 rows on the reference model,
        # ~4 ms.
        _rows_digest(
            AggregateDefinition.__table__,
            AggregateDefinition.model_id == model_id,
            exclude=_AGG_BOOKKEEPING_COLUMNS,
        ),
        # Digest only child fields consumed by the frozen projection and their
        # parent IDs. Counts and maximum timestamps can stay the same across a
        # committed update, and FK cascades can change a reference without
        # updating the row timestamp.
        _rows_digest(
            AggregateColumn.__table__, ac_w,
            include=("id", "aggregate_definition_id", "measure_id", "physical_col_name", "stat_type"),
        ),
        _rows_digest(
            AggregateRefreshPolicy.__table__, rp_w,
            include=("id", "aggregate_definition_id", "cron_expression", "is_enabled"),
        ),
        _rows_digest(Measure.__table__, ms_w, include=("id", "name")),
        select(Model.deployed_version_id)
        .where(Model.id == model_id).scalar_subquery(),
        select(Model.deploy_epoch).where(Model.id == model_id).scalar_subquery(),
    )
    return tuple(str(v) for v in (await db.execute(stmt)).one())


async def _load_aggregate_inventory(
    model_id: object, db: AsyncSession
) -> tuple[
    tuple[AggregateInventoryDefinition, ...],
    tuple[AggregateInventoryDefinition, ...],
]:
    """Return ``(active, inactive)`` for the model, hydrating only on change."""
    key = str(model_id)
    load_epoch = _AGG_INVENTORY_INVALIDATION_EPOCH
    load_model_epoch = _AGG_INVENTORY_MODEL_EPOCHS.get(key)
    if load_model_epoch is None:
        load_model_epoch = _advance_model_inventory_epoch(key)
    else:
        _AGG_INVENTORY_MODEL_EPOCHS.move_to_end(key)
    identity = await _aggregate_inventory_identity(model_id, db)
    cached = _AGG_INVENTORY_CACHE.get(key)
    if (
        cached is not None
        and cached[0] == load_epoch
        and cached[1] == identity
    ):
        _AGG_INVENTORY_CACHE.move_to_end(key)
        return cached[2], cached[3]

    eager = (
        selectinload(AggregateDefinition.columns)
        .selectinload(AggregateColumn.measure),
        # Bug-5148/Bug-8338: the serve-time overdue gate reads the aggregate's
        # refresh cron (via its policy) to detect a missed scheduled refresh.
        # Eager-load it so the matcher never issues a per-candidate query.
        selectinload(AggregateDefinition.refresh_policy),
    )
    active_rows = list((await db.execute(
        select(AggregateDefinition)
        .where(
            AggregateDefinition.model_id == model_id,
            AggregateDefinition.status == "fresh",
        )
        .options(*eager)
        .execution_options(populate_existing=True)
    )).scalars().all())
    inactive_rows = list((await db.execute(
        select(AggregateDefinition)
        .where(
            AggregateDefinition.model_id == model_id,
            AggregateDefinition.status != "fresh",
        )
        .options(*eager)
        .execution_options(populate_existing=True)
    )).scalars().all())

    names = await built_measure_names(db, model_id, [*active_rows, *inactive_rows])
    active = tuple(_freeze_aggregate_definition(row, names.get(row.id)) for row in active_rows)
    inactive = tuple(_freeze_aggregate_definition(row, names.get(row.id)) for row in inactive_rows)

    # Hydration uses several reads at READ COMMITTED. If the durable identity
    # moved, the pieces may describe different builds; let routing proceed
    # without an inventory until the next load can obtain a coherent one.
    if await _aggregate_inventory_identity(model_id, db) != identity:
        return (), ()
    # An explicit eviction can also forbid publishing this load for later use.
    if (
        _AGG_INVENTORY_INVALIDATION_EPOCH == load_epoch
        and _AGG_INVENTORY_MODEL_EPOCHS.get(key, 0) == load_model_epoch
    ):
        _AGG_INVENTORY_CACHE[key] = (load_epoch, identity, active, inactive)
        _AGG_INVENTORY_CACHE.move_to_end(key)
        if len(_AGG_INVENTORY_CACHE) > system_snapshot_get(_AGG_INVENTORY_CAPACITY_KEY):
            _AGG_INVENTORY_CACHE.popitem(last=False)
    return active, inactive


async def load_active_aggregates(
    model_id: object, db: AsyncSession, *, source_update_probe: bool = False,
) -> list[AggregateInventoryDefinition]:
    """
    Load all active AggregateDefinitions for the model, with their columns
    and the related Measure for each column (needed by the matcher).
    """
    active, inactive = await _load_aggregate_inventory(model_id, db)
    if not source_update_probe:
        return list(active)
    candidates = list(active)
    candidates.extend(
        item for item in inactive
        if item.source_update_invalidated and item.status in {"pending", "invalid"}
    )
    # These immutable copies belong only to the diagnostic routing pass.
    return [
        replace(item, status="fresh", is_stale=False, invalid_reason=None)
        if item.source_update_invalidated else item
        for item in candidates
    ]


async def load_quantile_coverage_by_column(
    aggregate_ids: list, db: AsyncSession
) -> dict:
    """Load persisted QuantileCoverage rows for the given aggregates, keyed by
    ``aggregate_column_id`` (Bug-6969/5891, spec §4.2).

    Returns ``{aggregate_column_id: QuantileCoverage-value-object}``. A pNN
    ``AggregateColumn`` WITHOUT a row is simply absent — the proof then treats it
    as ``unknown`` (ineligible in exact mode, I8/Gap D). Returns the immutable
    ``shared.quantile_contracts.QuantileCoverage`` value objects (not ORM rows)
    so the pure proof core never touches SQLAlchemy.
    """
    from decimal import Decimal, InvalidOperation

    from shared.db.models import QuantileCoverage as _QCRow
    from shared.quantile_contracts import QuantileCoverage as _QCValue

    if not aggregate_ids:
        return {}
    result = await db.execute(
        select(_QCRow)
        .where(_QCRow.aggregate_definition_id.in_(list(aggregate_ids)))
        .options(selectinload(_QCRow.aggregate_column))
    )
    out: dict = {}
    for row in result.scalars().all():
        try:
            frac = Decimal(str(row.fraction))
        except (InvalidOperation, ValueError):
            # A malformed fraction cannot be proven -> omit (fail closed).
            continue
        out[row.aggregate_column_id] = _QCValue(
            physical_column_name=row.aggregate_column.physical_col_name
            if row.aggregate_column is not None
            else "",
            semantic_measure_name=row.semantic_measure_name,
            input_expression_fingerprint=row.input_expression_fingerprint,
            fraction=frac,
            method=row.method,
            order_direction=row.order_direction,
            null_policy=row.null_policy,
            value_type=row.value_type,
            collation=row.collation,
            timezone=row.timezone,
            exactness=row.exactness,
            coverage_schema_version=row.coverage_schema_version,
        )
    return out


async def load_inactive_aggregates(
    model_id: object, db: AsyncSession
) -> list[AggregateInventoryDefinition]:
    """Load non-active aggregates for diagnostic skip-reason reporting."""
    _, inactive = await _load_aggregate_inventory(model_id, db)
    return list(inactive)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _collect_where_referenced_fields(
    query: LogicalQuery,
    *,
    dimension_map: dict,
    dimension_map_lower: dict,
    all_dim_map_for_filter: dict,
    all_dim_map_lower_for_filter: dict,
) -> set[str]:
    """Return canonical model dimension names referenced anywhere in the
    query's raw WHERE clause (Bug-5488).

    Only runs for the unresolvable-WHERE path: a resolvable WHERE is already
    fully represented by ``resolved_filters`` (and thus by the rewriter's
    ``filter_dim_names``), so walking it would be redundant. Complex passthrough
    queries skip semantic resolution entirely and go to source raw, so they need
    no column collection here either.

    The walk visits EVERY ``exp.Column`` in the WHERE subtree — including those
    nested inside function calls (``UPPER(TRIM(col))``) and on both sides of
    AND/OR compounds — and keeps only names that resolve to a known model
    DIMENSION (exact case first, then case-insensitive, including hidden
    dimensions that are valid WHERE predicates). Names that match nothing in the
    dimension maps (string literals parsed as columns, output aliases, CTE
    columns, function/keyword tokens) are ignored, so the set never captures a
    non-model token. The returned values are the canonical model names, ready to
    fold into the source rewriter's physical-column / join-table collection.

    Scope (deep-review finding, Bug-5488): only DIMENSIONS are collected, not
    measures. The source rewriter's filter backfill loads filter-only columns
    from the ``Dimension`` table, and ``_get_phys_expr`` resolves a measure only
    when it is in ``resolved_measures``/``_order_measures`` — neither of which
    holds a measure referenced ONLY inside the WHERE. Collecting a measure name
    here would therefore add it to ``filter_dim_names`` without the source path
    being able to resolve it, so it is deliberately excluded. A measure used
    only inside an unresolvable WHERE predicate (an unusual shape — measures
    normally appear in SELECT/HAVING) remains out of scope for this fix.
    """
    if not getattr(query, "has_unresolvable_where", False):
        return set()
    if getattr(query, "has_complex_sql", False):
        return set()
    raw_sql = getattr(query, "raw_query", None)
    if not raw_sql:
        return set()

    from sqlglot import exp as _sg_exp

    try:
        ast = raw_query_statement(query)
    except Exception:
        # Parse failure: the rewriter's raw-WHERE path will re-parse and fail
        # loudly itself; collecting nothing here is the safe (no-op) direction.
        return set()

    ast = flatten_identity_derived_table(ast)
    select_node = ast if isinstance(ast, _sg_exp.Select) else ast.find(_sg_exp.Select)
    if select_node is None:
        return set()
    where_node = select_node.args.get("where")
    if where_node is None:
        return set()

    referenced: set[str] = set()
    for col in where_node.find_all(_sg_exp.Column):
        name = col.name
        if not name:
            continue
        resolved = (
            dimension_map.get(name)
            or dimension_map_lower.get(name.lower())
            or all_dim_map_for_filter.get(name)
            or all_dim_map_lower_for_filter.get(name.lower())
        )
        if resolved is None:
            continue
        canonical = getattr(resolved, "name", None)
        if canonical:
            referenced.add(canonical)
    return referenced


def _bind_having(
    query: LogicalQuery,
    tree: Any,
    resolve_column: Callable[[str, bool], tuple[Any, Any]],
    *,
    slug: str,
    scoped: bool,
    refuse_source_name: Callable[[str, bool], None],
    input_names: set[str],
    input_names_exact: set[str],
) -> tuple[LogicalQuery, BoundHavingColumns]:
    """Bind an ordinary grouped predicate over the same namespace as SELECT."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

    from src.rewrite.dialects import is_bare_session_keyword

    dialect = query.input_dialect or "postgres"
    try:
        if tree is None and query.raw_query:
            tree = raw_query_statement(query)
        select = tree.unnest() if tree is not None else None
        written = select.args.get("having") if isinstance(select, exp.Select) else None
        having = written.copy() if written is not None else sqlglot.parse_one(
            query.having_raw, read="postgres", into=exp.Having,
        )
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError) as exc:
        raise SemanticBindingError("Cannot bind HAVING: invalid clause.") from exc

    source = select.args.get("from_") if isinstance(select, exp.Select) else None
    relation = source.this if source is not None else None

    def identifier_key(identifier: exp.Identifier) -> str:
        return normalize_identifiers(identifier.copy(), dialect=dialect).name

    qualifiers = {}
    if isinstance(relation, exp.Table):
        alias = relation.args.get("alias")
        qualifiers["table"] = identifier_key(alias.this if alias else relation.this)
        if not alias:
            for part in ("db", "catalog"):
                if identifier := relation.args.get(part):
                    qualifiers[part] = identifier_key(identifier)

    aliases: dict[str, list[exp.Expression]] = {}
    for item in select.expressions if isinstance(select, exp.Select) else ():
        if isinstance(item, exp.Alias):
            label = identifier_key(item.args["alias"])
            aliases.setdefault(label, []).append(item.this)
    inputs = BoundHavingColumns()

    def bind_input(column: exp.Column, *, has_output_alias: bool = False) -> bool:
        session_keyword = is_bare_session_keyword(column, include_system_user=False)
        if session_keyword and dialect in {"postgres", "postgresql"}:
            return True
        name = column.name
        exact = bool(column.this.args.get("quoted"))
        dimension, measure = resolve_column(name, exact)
        field = dimension if dimension is not None else measure
        valid_qualifier = all(
            identifier_key(column.args[part]) == qualifiers.get(part)
            for part in ("table", "db", "catalog") if column.args.get(part)
        )
        key = name if exact else name.lower()
        reserved = key in (input_names_exact if exact else input_names)
        if field is None and has_output_alias and not reserved:
            return False
        if field is None:
            refuse_source_name(name, exact)
        if field is None or not valid_qualifier or column.is_star:
            if scoped:
                raise ScopedNamespaceBindingError(
                    "A requested name is outside the prepared model surface."
                )
            reference = column.sql(dialect=dialect) if column.table else name
            raise UndefinedColumnBindingError(f"Unknown column: {reference!r} in model {slug!r}")
        fields = inputs.dimensions if dimension is not None else inputs.measures
        fields[field.name] = field
        if field.name != name or name != name.lower() or session_keyword:
            column.set("this", exp.to_identifier(field.name, quoted=True))
        return True

    for column in list(having.find_all(exp.Column)):
        definitions = []
        if not column.table and not column.is_star and column.find_ancestor(exp.AggFunc) is None:
            label = identifier_key(column.this)
            definitions = aliases.get(label, [])
        if bind_input(column, has_output_alias=bool(definitions)):
            continue
        # The compatibility fallback is for bare, output-only aliases. Bind
        # the expanded expression's inputs before handing it to any renderer.
        value = definitions[0].copy()
        if len(definitions) > 1:
            first = normalize_identifiers(value.unnest().copy(), dialect=dialect)
            if any(
                normalize_identifiers(other.unnest().copy(), dialect=dialect) != first
                for other in definitions[1:]
            ):
                raise SemanticBindingError(f'HAVING "{column.name}" is ambiguous')
        for operand in value.find_all(exp.Column):
            bind_input(operand)
        column.replace(exp.Paren(this=value))

    raw_query = query.raw_query
    rewritten = tree
    if written is not None and written != having:
        rewritten = tree.copy()
        rewritten.unnest().set("having", having)
        raw_query = rewritten.sql(dialect=dialect)
    bound_query = dataclasses.replace(
        query, raw_query=raw_query, having_raw=having.sql(dialect="postgres"),
        having_columns=sorted(inputs.dimensions.keys() | inputs.measures.keys()),
    )
    if rewritten is not None:
        retain_raw_query_statement(bound_query, rewritten.copy())
    return bound_query, inputs


def _reject_unknown_unresolvable_where_columns(
    query: LogicalQuery,
    *,
    model: Model,
    dimension_map: dict,
    dimension_map_lower: dict,
    measure_map: dict,
    measure_map_lower: dict,
    all_dim_map_for_filter: dict,
    all_dim_map_lower_for_filter: dict,
    all_measure_map: dict,
    all_measure_map_lower: dict,
) -> None:
    """F-003-02: named bind error for function-wrapped unknown WHERE columns.

    After the known-name harvest, any remaining ``exp.Column`` in the raw WHERE
    that is not a modelled name, SELECT alias, or parameter raises
    ``SemanticBindingError`` with the same message as the extractable path.
    Skip when ``has_complex_sql`` (containment already walks columns).
    """
    if not getattr(query, "has_unresolvable_where", False):
        return
    if getattr(query, "has_complex_sql", False):
        return
    raw_sql = getattr(query, "raw_query", None)
    if not raw_sql:
        return

    from sqlglot import exp as _sg_exp

    try:
        ast = raw_query_statement(query)
    except Exception:
        return

    ast = flatten_identity_derived_table(ast)
    select_node = ast if isinstance(ast, _sg_exp.Select) else ast.find(_sg_exp.Select)
    if select_node is None:
        return
    where_node = select_node.args.get("where")
    if where_node is None:
        return

    select_aliases: set[str] = set()
    for se in getattr(query, "select_expressions", []) or []:
        alias = getattr(se, "alias", None)
        if alias:
            select_aliases.add(str(alias).lower())
    for expr in select_node.expressions or []:
        if isinstance(expr, _sg_exp.Alias) and expr.alias:
            select_aliases.add(str(expr.alias).lower())

    slug = getattr(model, "slug", "") or getattr(query, "model_id", "")
    for col in where_node.find_all(_sg_exp.Column):
        if isinstance(getattr(col, "this", None), _sg_exp.Star) or col.name == "*":
            continue
        name = col.name
        if not name:
            continue
        nl = name.lower()
        if nl in select_aliases:
            continue
        if name.startswith("$") or name.startswith("@"):
            continue
        resolved = (
            dimension_map.get(name)
            or dimension_map_lower.get(nl)
            or measure_map.get(name)
            or measure_map_lower.get(nl)
            or all_dim_map_for_filter.get(name)
            or all_dim_map_lower_for_filter.get(nl)
            or all_measure_map.get(name)
            or all_measure_map_lower.get(nl)
        )
        if resolved is None:
            raise SemanticBindingError(
                f"Unknown column: {name!r} in model {slug!r}"
            )


def _scope_local_columns(select: Any) -> list[Any]:
    """Every ``exp.Column`` that belongs to THIS scope's own clauses.

    ``traverse_scope`` gives each SELECT / subquery / CTE body its own scope, but
    ``Scope.columns`` deliberately OMITS some positions — notably a column inside
    a ``HAVING`` aggregate (``HAVING SUM(secret) > 0``) — which would let an
    unmodelled column slip past a ``scope.columns``-only walk (a real containment
    bypass). Conversely, walking ``scope.expression.find_all(Column)`` re-visits
    the CTE-definition subtree that belongs to a CHILD scope (double counting).

    This collector walks every direct clause arg of the SELECT EXCEPT ``with``
    (the CTE definitions are their own scopes), and within each clause prunes any
    column that sits under a NESTED ``Select`` / ``Subquery`` (a child scope that
    ``traverse_scope`` reports separately). The result is exactly the columns
    physically evaluated in this scope's SELECT/WHERE/GROUP/HAVING/QUALIFY/ORDER/
    JOIN-ON positions.
    """
    from sqlglot import exp as _exp

    cols: list[Any] = []
    for key, arg in select.args.items():
        if key == "with" or arg is None:
            continue
        nodes = arg if isinstance(arg, list) else [arg]
        for node in nodes:
            if not isinstance(node, _exp.Expression):
                continue
            for col in node.find_all(_exp.Column):
                anc = col.parent
                nested = False
                while anc is not None and anc is not select:
                    # A set-operation's direct SELECT argument is already a
                    # child scope, just like a deeper subquery.
                    if isinstance(anc, (_exp.Select, _exp.Subquery)):
                        nested = True
                        break
                    anc = anc.parent
                if not nested:
                    cols.append(col)
    return cols


def _scope_projection_aliases(expr: Any, dialect: str) -> set[str]:
    """Output names THIS scope's own projection DEFINES (explicit aliases only).

    These are names the QUERY itself creates — ``SUM(x) AS total``,
    ``CASE ... END AS band``, ``ROW_NUMBER() OVER (...) AS rn`` — as opposed to
    names it READS from a source relation. A bare column projection
    (``SELECT region``) defines nothing new and is deliberately NOT collected:
    it is a physical read and must stay subject to model containment.

    Every top-level set-operation branch is enumerated, because the output names
    of a ``... UNION ...`` are the FIRST branch's aliases but any branch may
    carry them in a differently-shaped projection.
    """
    from sqlglot import exp as _exp
    from sqlglot.optimizer.normalize_identifiers import normalize_identifiers

    aliases: set[str] = set()
    for sel in _setop_branch_selects(expr):
        for proj in sel.selects:
            if isinstance(proj, _exp.Alias):
                alias = proj.args["alias"]
                if alias.name:
                    aliases.add(normalize_identifiers(alias.copy(), dialect=dialect).name)
    return aliases


def _standalone_order_by_columns(expr: Any) -> set[int]:
    """``id()`` of every column that stands ALONE as an ORDER BY term here.

    Alias visibility in SQL is CLAUSE-SPECIFIC, and only this position is safe to
    resolve against the query's own projection:

    * ``ORDER BY <name>`` — when a bare name matches BOTH an output alias and an
      input column, the standard (and PostgreSQL, BigQuery, T-SQL) resolve it to
      the OUTPUT column. The alias always wins, so exempting it from model
      containment can never hide a physical read.
    * ``GROUP BY`` / ``HAVING`` — the INPUT column wins over an output name, so a
      name that matched an unmodelled physical column would be a real physical
      read wearing an alias's clothes. Not exempted (fail closed).
    * ``WHERE`` / ``JOIN ON`` / the SELECT list itself — output names are not
      visible at all; every bare name there is an input column. Not exempted.

    The name must also STAND ALONE: ``ORDER BY total`` resolves to the output
    column, ``ORDER BY total + 1`` does not (an output name cannot be used inside
    an expression), so only the whole-term position is collected.
    """
    from sqlglot import exp as _exp

    order = expr.args.get("order") if hasattr(expr, "args") else None
    if order is None:
        return set()
    positions: set[int] = set()
    for term in (order.args.get("expressions") or []):
        node = term.this if isinstance(term, _exp.Ordered) else term
        if isinstance(node, _exp.Column):
            positions.add(id(node))
    return positions


def _standalone_group_by_columns(expr: Any) -> set[int]:
    """``id()`` of every column that stands ALONE as a GROUP BY term.

    F-003-05 / Bug-9059: PostgreSQL may GROUP BY a SELECT output alias iff
    that name is NOT also an input column. HAVING still fail-closed.
    """
    from sqlglot import exp as _exp

    group = expr.args.get("group") if hasattr(expr, "args") else None
    if group is None:
        return set()
    positions: set[int] = set()
    for term in (group.args.get("expressions") or []):
        node = term.this if isinstance(term, _exp.Alias) else term
        while isinstance(node, _exp.Paren):
            node = node.this
        if isinstance(node, _exp.Column):
            positions.add(id(node))
    return positions


def _source_published_columns(source: Any, reference: Any = None) -> set[str]:
    """Names published by this reference, after both positional alias lists."""
    expression = source.expression if hasattr(source, "sources") else source
    aliases = list(getattr(source, "outer_columns", None) or expression.alias_column_names)
    outputs = (
        _proven_scope_outputs(source, {}, set())
        if hasattr(source, "sources") else aliases
    )
    if outputs is None:
        outputs = (_proven_scope_outputs(source, {}, set(), allow_partial=True) or aliases)
    # A CTE can be selected more than once, each time with different names.
    # Its definition's names are already applied by _proven_scope_outputs.
    if reference is not None and reference.alias_column_names:
        renamed = reference.alias_column_names
        outputs = [*renamed, *outputs[len(renamed):]]
    return {str(name).lower() for name in outputs if name and outputs.count(name) == 1}


def _selected_scope_sources(scope: Any) -> dict[str, tuple[Any, Any]]:
    """Keep each selected reference and source; unused lexical CTEs are not inputs."""
    return scope.selected_sources


def _correlated_source_binding(scope: Any, qualifier: str, name: str) -> str | None:
    """Resolve an otherwise-local-unbound ref through its actual parent source."""
    from sqlglot import exp as _exp

    parent = getattr(scope, "parent", None)
    while parent is not None:
        sources = _selected_scope_sources(parent)
        if qualifier:
            selected = sources.get(qualifier)
            if selected is not None:
                reference, source = selected
                if isinstance(source, _exp.Table):
                    return "physical"
                if name in _source_published_columns(source, reference):
                    return "query"
        else:
            published = [source for reference, source in sources.values()
                         if name in _source_published_columns(source, reference)]
            physical = [source for _reference, source in sources.values() if isinstance(source, _exp.Table)]
            if published and physical:
                raise SemanticBindingError(
                    f"Cannot resolve correlated column {name!r} to one source; query rejected for safety."
                )
            if len(published) == 1:
                return "query"
            if len(published) > 1:
                raise SemanticBindingError(
                    f"Cannot resolve correlated column {name!r} to one source; query rejected for safety."
                )
            if len(physical) == 1:
                return "physical"
            if len(physical) > 1:
                raise SemanticBindingError(
                    f"Cannot resolve correlated column {name!r} to one source; query rejected for safety."
                )
        parent = getattr(parent, "parent", None)
    return None


def _setop_branch_selects(expr: Any) -> list[Any]:
    """Top-level projecting SELECTs of a (possibly set-operation) sub-scope.

    For a plain ``Select`` this is ``[expr]``. For a UNION / EXCEPT / INTERSECT it
    is the SELECTs of every top-level branch (recursively through nested set-ops),
    but NOT SELECTs nested inside a branch's own subqueries (those are separate
    scopes). Used to detect a star projection in ANY branch: sqlglot reports a
    set-op scope's ``.selects`` as only its FIRST branch, so a ``... UNION SELECT *
    ...`` CTE would otherwise be misclassified NAMED and leak the star branch's
    unmodelled columns (Fable-round-3 residual).
    """
    from sqlglot import exp as _exp

    if isinstance(expr, (_exp.Subquery, _exp.Paren, _exp.Lateral)):
        return _setop_branch_selects(expr.this)
    if isinstance(expr, _exp.Select):
        return [expr]
    if isinstance(expr, (_exp.Union, _exp.Except, _exp.Intersect)):
        out: list[Any] = []
        out.extend(_setop_branch_selects(expr.this))
        out.extend(_setop_branch_selects(expr.args.get("expression")))
        return out
    return []


def _setop_branch_scopes(scope: Any) -> list[Any]:
    if scope.union_scopes:
        return [branch for child in scope.union_scopes for branch in _setop_branch_scopes(child)]
    return [scope]


def _proven_scope_outputs(
    scope: Any,
    cache: dict[int, list[str] | None],
    active: set[int],
    *, allow_partial: bool = False,
) -> list[str] | None:
    """Return ordered names provably published by a derived ``Scope``.

    Bug-9458: an identity ``SELECT *`` wrapper over another derived relation
    carries that relation's query-defined aliases (for example ``cnt`` or
    ``rate``).  ``sqlglot`` exposes the wrapper as a STAR scope, so the normal
    physical-column containment check cannot see those names.  Only a wrapper
    whose star resolves to one fully-known derived scope is accepted here.
    Named calculations may extend that closed output set; their inputs are
    still validated in their own scope. Physical-table and ambiguous stars
    remain opaque and continue through the fail-closed model vocabulary check.
    """
    from sqlglot import exp

    key = id(scope)
    if key in cache:
        return cache[key]
    if key in active:
        # Defensive cycle guard for future sqlglot scope graph changes.
        return None
    active.add(key)
    try:
        analysis_scope = scope
        if isinstance(scope.expression, exp.Lateral):
            inner = scope.expression.this.unnest()
            children = [child for child in scope.subquery_scopes if child.expression is inner]
            if len(children) != 1:
                cache[key] = None
                return None
            analysis_scope = children[0]
        branches = _setop_branch_selects(analysis_scope.expression)
        branch_scopes = _setop_branch_scopes(analysis_scope)
        if not branches:
            cache[key] = None
            return None

        outputs: list[str] = []
        for branch_index, branch in enumerate(branches):
            projections = list(getattr(branch, "selects", None) or [])
            if sum(isinstance(projection, exp.Star) or (
                isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
            ) for projection in projections) > 1:
                cache[key] = None
                return None
            branch_outputs: list[str] = []
            for projection in projections:
                is_star = isinstance(projection, exp.Star) or (
                    isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
                )
                if not is_star:
                    name = projection.alias_or_name.lower()
                    if not name and not allow_partial:
                        cache[key] = None
                        return None
                    branch_outputs.append(name)
                    continue
                qualifier = (
                    (getattr(projection, "table", "") or "").lower()
                    if isinstance(projection, exp.Column) else ""
                )
                # A set's wrapper has no FROM sources. Its stars belong to
                # the individual branches, including their own CTE bindings.
                if branch_index >= len(branch_scopes):
                    cache[key] = None
                    return None
                sources = _selected_scope_sources(branch_scopes[branch_index])
                selected = sources.get(qualifier) if qualifier else (
                    next(iter(sources.values())) if len(sources) == 1 else None
                )
                if selected is None or not isinstance(selected[1], type(scope)):
                    cache[key] = None
                    return None
                reference, child = selected
                child_outputs = _proven_scope_outputs(child, cache, active)
                if child_outputs is None:
                    cache[key] = None
                    return None
                renamed = reference.alias_column_names
                branch_outputs.extend([*renamed, *child_outputs[len(renamed):]])
            if not branch_outputs:
                cache[key] = None
                return None
            # A set operation publishes only its first branch's output names.
            # Validate later branches too, without adding their private names.
            if branch_index == 0:
                outputs = branch_outputs

        aliases = list(getattr(scope, "outer_columns", None) or (
            scope.expression.alias_column_names if isinstance(scope.expression, exp.Lateral) else []
        ))
        # SQLGlot represents a recursive self-reference by a CTE scope over
        # its anchor branch. That placeholder loses outer_columns, but the
        # enclosing definition still owns the explicit output namespace.
        expression = scope.expression
        if not aliases and scope.is_cte and isinstance(expression.parent, exp.SetOperation):
            cte = expression.parent.parent
            if (isinstance(cte, exp.CTE) and isinstance(cte.parent, exp.With)
                    and cte.parent.args.get("recursive")):
                aliases = cte.alias_column_names
        outputs = [str(name).lower() for name in [*aliases, *outputs[len(aliases):]]]
        if not allow_partial and len(set(outputs)) != len(outputs):
            cache[key] = None
            return None
        cache[key] = outputs
        return outputs
    finally:
        active.discard(key)


def _validate_complex_sql_columns(
    query: LogicalQuery,
    model: Model,
    model_physical_columns: set[str] | None,
    reads: set[str] | None = None,
    *,
    collect_only: bool = False,
    ast: Any = None,
    skip_root_having: bool = False,
    check_model_input: Callable[[str, bool], None] | None = None,
) -> set[str]:
    """Fail closed unless every physical column in complex SQL is modelled.

    F-003-02 (SECURITY): walks every ``exp.Column`` reference across ALL scopes
    of the raw complex SQL (CTEs, derived tables, subqueries, set operations,
    window functions) and requires each PHYSICAL column reference to be a
    modelled physical column of the deployed model. Intermediate names produced
    by a CTE / derived-table (sub-scope) projection are exempt — they are result
    aliases, not physical source columns, and each sub-scope validates its OWN
    physical reads. A reference that is neither a modelled physical column nor a
    provable sub-scope output is REJECTED (``SemanticBindingError``).

    Fail-closed triggers (all raise rather than pass):
      * ``model_physical_columns`` unavailable (could not resolve the model's
        column vocabulary) — cannot prove containment.
      * raw SQL unparseable / scope analysis fails — a degraded parse could hide
        an unmodelled column reference behind a non-``exp.Column`` token.
      * any physical column reference not present in the model set.

    Bug-10457: when ``reads`` is given, every name proven to be a physical (or
    model field) read is added to it, and ``"*"`` is added when the statement
    reads through a star (bare ``*``, ``alias.*`` or a star sub-scope), whose
    columns cannot be enumerated. ``COUNT(*)`` reads no column value.

    Hidden-field namespace preparation reuses this walk with ``collect_only``:
    it resolves the returned input columns to ids before normal binding and
    containment. This does not admit the query or skip its later validation.

    """
    from sqlglot import exp
    from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
    from sqlglot.optimizer.scope import Scope, traverse_scope

    from src.rewrite.model_scope import model_join_using_names

    slug = getattr(model, "slug", "") or getattr(query, "model_id", "")

    raw_sql = getattr(query, "raw_query", "") or ""
    if not raw_sql.strip():
        # No query text to analyse. A complex query with no raw text cannot have
        # its columns proven contained, but neither can it reference one — the
        # table-containment gate already rejected unknown FROM tables. Nothing to
        # validate here.
        return set()

    input_dialect = getattr(query, "input_dialect", None) or "postgres"
    try:
        if ast is None:
            ast = raw_query_statement(query)
        scopes = traverse_scope(ast)
    except Exception as e:
        # A parse / scope failure means an unmodelled column could be hidden in
        # a token we cannot classify — fail closed.
        raise SemanticBindingError(
            f"Cannot verify column containment for model {slug!r}: the query "
            f"could not be structurally analysed ({e}). Query rejected for safety."
        ) from e

    # First pass: are there any PHYSICAL column references to validate at all?
    # A pure ``SELECT *`` passthrough (no explicit column tokens) references no
    # physical column, so it needs no vocabulary — mirrors the Bug-6964 table
    # gate, which allows ``SELECT * FROM model`` under an empty snapshot. Only
    # when a physical column IS referenced do we require the model's column
    # vocabulary; if that vocabulary is unavailable, fail closed.
    _model_set = model_physical_columns or set()
    unmodelled: set[str] = set()
    saw_physical_ref = False
    # Bug-9458: cache only the names that can be proven to survive an identity
    # SELECT * wrapper.  Unknown/physical stars deliberately remain ``None``.
    proven_scope_outputs: dict[int, list[str] | None] = {}
    for scope in scopes:
        # Classify each CTE / derived-table (sub-scope) source of THIS scope.
        #
        # A NAMED sub-scope projects its output columns explicitly, so a reference
        # into it (``q.col`` or a bare ``col`` matching an output name) is an
        # intermediate result validated inside that sub-scope — safe to exempt.
        #
        # A STAR sub-scope (``SELECT * FROM physical_table``) enumerates NOTHING
        # by name, yet its star silently carries every PHYSICAL column of the
        # underlying (model-validated) table at execution. So a reference into a
        # star sub-scope is effectively a PHYSICAL read and MUST be a modelled
        # physical column — otherwise ``WITH q AS (SELECT * FROM model) SELECT
        # salary FROM q`` (or ``... SELECT salary AS region FROM q``) would
        # disclose an unmodelled source column
        # (Fable FINDING-1). Its underlying physical column set is a SUBSET of the
        # model's, so the model set is the correct, sound vocabulary to check.
        #
        # Names THIS scope's own projection defines, and the ORDER BY positions
        # where SQL resolves a bare name to one of them (see the two helpers).
        projection_aliases = _scope_projection_aliases(scope.expression, input_dialect)
        if isinstance(scope.expression, exp.SetOperation):
            # A set's ORDER BY reads its first branch's published columns.
            # Its own scope has no FROM source; every branch still validates
            # its physical reads independently below.
            projection_aliases = set(
                _proven_scope_outputs(scope, proven_scope_outputs, set()) or ()
            )
        order_alias_positions = (
            _standalone_order_by_columns(scope.expression)
            if projection_aliases else set()
        )
        group_alias_positions = (
            _standalone_group_by_columns(scope.expression)
            if projection_aliases else set()
        )
        subscope_outputs: set[str] = set()       # names from NAMED sub-scopes only
        named_subscope_aliases: set[str] = set()
        star_subscope_aliases: set[str] = set()
        star_named_outputs: dict[str, set[str]] = {}
        star_propagated_outputs: dict[str, set[str]] = {}
        physical_source_count = 0
        any_star_subscope = False
        selected_sources = _selected_scope_sources(scope)
        for src_name, (reference, src) in selected_sources.items():
            if isinstance(src, Scope):
                alias_lc = (src_name or "").lower()
                # Enumerate the projections of EVERY top-level branch (a set-op
                # sub-scope reports only its FIRST branch via ``.selects``, so a
                # ``... UNION SELECT * ...`` CTE would hide its star branch —
                # Fable-round-3 residual). ``_branch_projs`` is empty for a LATERAL
                # outer source Scope (Fable FINDING 2-1).
                _branch_selects = _setop_branch_selects(src.expression)
                _branch_projs = [p for s in _branch_selects for p in s.selects]
                projects_star = any(
                    isinstance(proj, exp.Star)
                    or (isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star))
                    for proj in _branch_projs
                )
                # A sub-scope is NAMED (safe to exempt references into it) ONLY when
                # EVERY branch's projection is fully enumerable by name: NON-EMPTY
                # and star-free. An EMPTY projection is NOT enumerable — sqlglot
                # reports a LATERAL derived table's outer source Scope with no
                # selects (the actual ``SELECT *`` lives in a separate intermediate
                # scope), so treat it as OPAQUE (star) and fail closed. Otherwise a
                # reference into a star / set-op-star / lateral sub-scope would
                # disclose an unmodelled physical column.
                if projects_star or not _branch_projs:
                    star_subscope_aliases.add(alias_lc)
                    any_star_subscope = True
                    # Bug-9045 mixed ``*`` + named projection: the named
                    # ALIAS outputs are query-defined, not physical reads.
                    named_from_star = {
                        (getattr(proj, "alias", "") or "").lower()
                        for proj in _branch_projs
                        if isinstance(proj, exp.Alias) and getattr(proj, "alias", None)
                    }
                    if named_from_star and not (src.outer_columns or reference.alias_column_names):
                        star_named_outputs[alias_lc] = named_from_star
                    known_outputs = _proven_scope_outputs(
                        src, proven_scope_outputs, set(),
                    )
                    if known_outputs:
                        renamed = reference.alias_column_names
                        star_propagated_outputs[alias_lc] = {
                            str(name).lower() for name in [*renamed, *known_outputs[len(renamed):]]
                        }
                else:
                    named_subscope_aliases.add(alias_lc)
                    subscope_outputs.update(_source_published_columns(src, reference))
            elif isinstance(src, exp.Table):
                physical_source_count += 1

        # INTEG-06: the exemptions below that consult ``relation_alias_lists``
        # (an AST-wide ``AS x(a,b)`` / ``WITH t(c)`` map built once) must only
        # honour names a source of THIS scope publishes. Matching ANY relation's
        # published list statement-wide would suppress validation for an
        # unrelated name a DIFFERENT scope's relation happens to publish. Keys of
        # selected sources are the relations actually read here.
        scope_source_aliases = {(k or "").lower() for k in selected_sources}
        source_published_names = {
            (alias or "").lower(): _source_published_columns(source, reference)
            for alias, (reference, source) in selected_sources.items()
        }
        scope_published_names: set[str] = set().union(*source_published_names.values()) if source_published_names else set()
        values_published_counts: dict[str, int] = {}
        for _src_alias, (_reference, _src) in selected_sources.items():
            if (
                isinstance(_src, Scope)
                and isinstance(_src.expression, exp.Values)
            ):
                # The JDBC gateway's BI normalizer may remove ``v.`` from
                # references while preserving ``AS v(multiplier)``.  Keep this
                # exemption limited to explicitly published VALUES names; a
                # malformed/unknown name still falls through to containment.
                for _published_name in source_published_names.get(_src_alias.lower(), set()):
                    values_published_counts[_published_name] = (
                        values_published_counts.get(_published_name, 0) + 1
                    )

        for identifier in model_join_using_names(scope):
            name = identifier.name
            saw_physical_ref = True
            if check_model_input is not None:
                check_model_input(name, bool(identifier.args.get("quoted")))
            if name.lower() not in _model_set:
                unmodelled.add(name)
            if reads is not None:
                reads.add(name.lower())

        root_having = (
            scope.expression.args.get("having")
            if skip_root_having and scope.expression is ast.unnest() else None
        )
        for col in _scope_local_columns(scope.expression):
            if root_having is not None and col.find_ancestor(exp.Having) is root_having:
                continue
            # PostgreSQL's bare session keywords are expressions, not model reads.
            # Other input dialects keep their own ordinary column interpretation.
            from src.rewrite.dialects import is_bare_session_keyword
            if input_dialect in {"postgres", "postgresql"} and is_bare_session_keyword(col, include_system_user=False):
                continue
            # A QUALIFIED star ``alias.*`` parses to ``Column(this=Star, name='*')``
            # and IS collected by find_all(Column) (a bare ``*`` is a plain
            # ``exp.Star`` and is NOT). It expands to the already table-contained
            # relation's physical columns and discloses nothing beyond a bare
            # ``SELECT *`` (which is exempt), so skip it — otherwise an ordinary
            # ``SELECT t.* FROM model t`` JOIN passthrough would false-reject on a
            # literal column named "*" (Fable FINDING 2-2).
            if isinstance(getattr(col, "this", None), exp.Star) or col.name == "*":
                if reads is not None:
                    reads.add("*")
                continue
            name = (col.name or "").lower()
            if not name or (name.startswith(("$", "@")) and not col.this.args.get("quoted")):
                continue
            qualifier = (col.table or "").lower()
            output_name = name
            if projection_aliases and not qualifier and not isinstance(scope.expression, exp.SetOperation):
                output_name = normalize_identifiers(col.this.copy(), dialect=input_dialect).name
            # Bug-9045: ``AS x(a, b)`` / ``WITH t(c) AS`` publish names that
            # are not physical source columns. INTEG-06: only honour these when
            # the qualifier / published name belongs to a source visible in THIS
            # scope, not any statement-wide relation that shares the alias.
            if (
                qualifier
                and qualifier in scope_source_aliases
                and name in source_published_names.get(qualifier, set())
            ):
                continue
            if (
                not qualifier
                and physical_source_count == 0
                and name in scope_published_names
            ):
                continue
            if (
                not qualifier
                and values_published_counts.get(name) == 1
                and name not in _model_set
            ):
                continue
            # Bug-9045 mixed star: ``q.extra`` / bare ``extra`` from
            # ``SELECT *, 1 AS extra`` is a named output, not a physical read.
            if qualifier and name in star_named_outputs.get(qualifier, set()):
                continue
            # Bug-9458: a qualified reference into an identity STAR wrapper may
            # be one of the fully-proven names emitted by its named inner scope.
            # Physical-table stars never enter this map.
            if qualifier and name in star_propagated_outputs.get(qualifier, set()):
                continue
            if (
                not qualifier
                and physical_source_count == 0
                and any(name in named for named in star_named_outputs.values())
            ):
                continue
            if (
                not qualifier
                and physical_source_count == 0
                and any(name in names for names in star_propagated_outputs.values())
            ):
                continue
            # Bug-12482: a standalone ORDER BY alias is this scope's output,
            # even when a UNION has no physical source. Resolve it before the
            # physical/correlated fallback. Child projection reads are still
            # validated in their own scopes; qualified names and expressions
            # remain subject to containment.
            if (
                not qualifier
                and output_name in projection_aliases
                and id(col) in order_alias_positions
            ):
                continue
            # F-003-05 / Bug-9059: PostgreSQL GROUP BY of a SELECT alias is
            # an output grouping iff that name is not a selected input.
            # INTEG-07: require a NON-EMPTY vocabulary — with an empty ``_model_set``
            # ``name not in _model_set`` is vacuously true, so the exemption would
            # wrongly fire and let an unverifiable GROUP BY name through. Fall
            # through to the physical-read / empty-vocabulary fail-closed instead.
            if (
                not qualifier
                and output_name in projection_aliases
                and id(col) in group_alias_positions
                and _model_set
                and name not in scope_published_names
                and (name not in _model_set or (
                    physical_source_count == 0 and not any_star_subscope
                ))
            ):
                continue
            # 1. Qualified by a NAMED sub-scope alias -> intermediate output name,
            #    validated inside that sub-scope. Exempt. (A STAR sub-scope alias
            #    is NOT exempt — it falls through to the physical-read check.)
            if qualifier and qualifier in named_subscope_aliases:
                continue
            # 2. Resolve an unqualified ref with no local physical source against
            #    this exact scope's named outputs, then its correlated parents.
            #    A statement-wide alias spelling is never evidence of a binding.
            if not qualifier and physical_source_count == 0 and not any_star_subscope:
                if name in subscope_outputs:
                    continue
                correlated = _correlated_source_binding(scope, "", name)
                if correlated == "query":
                    continue
                if correlated != "physical":
                    raise SemanticBindingError(
                        f"Cannot resolve column {name!r} to a source in model {slug!r}; query rejected for safety."
                    )
            # 3. Unqualified name that provably matches a NAMED sub-scope output of
            #    THIS scope -> an intermediate result reference, not a physical
            #    read. Exempt.
            if not qualifier and name in subscope_outputs:
                continue
            # 4. This is a PHYSICAL column read (direct scan, or a reference into a
            #    star sub-scope whose star expands to physical columns). It must be
            #    a modelled physical column of the deployed model. Record that we
            #    saw a physical read so the empty-vocabulary case fails closed.
            if qualifier and qualifier not in scope_source_aliases:
                correlated = _correlated_source_binding(scope, qualifier, name)
                if correlated == "query":
                    continue
                if correlated != "physical":
                    raise SemanticBindingError(
                        f"Cannot resolve column {qualifier}.{name} to a source in model {slug!r}; query rejected for safety."
                    )
            saw_physical_ref = True
            if check_model_input is not None:
                check_model_input(col.name, bool(col.this.args.get("quoted")))
            if name not in _model_set:
                unmodelled.add(col.name)
            if reads is not None:
                reads.add(name)

    if reads is not None and any(
        not isinstance(star.parent, exp.Count) for star in ast.find_all(exp.Star)
    ):
        reads.add("*")

    # Empty model vocabulary + at least one physical column read -> we cannot
    # prove containment. Fail closed (never authorise an unverifiable read).
    if not collect_only and saw_physical_ref and not _model_set:
        raise SemanticBindingError(
            f"Cannot verify column containment for model {slug!r}: the deployed "
            "model's physical columns are unavailable. Query rejected for safety."
        )

    if not collect_only and unmodelled:
        readable = ", ".join(sorted(unmodelled))
        raise SemanticBindingError(
            f"Unknown column(s) {readable} in model {slug!r}. Complex SQL may "
            "only reference columns exposed by the deployed model."
        )

    # Result-column vocabulary: what the OUTERMOST projection names. Reached only
    # after every physical reference above was proven contained.
    projection_names: set[str] = set()
    for sel in _setop_branch_selects(ast):
        for proj in sel.selects:
            if isinstance(proj, exp.Star) or (
                isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star)
            ):
                continue
            out = (getattr(proj, "alias_or_name", "") or "").lower()
            if out:
                projection_names.add(out)
    return projection_names


async def bind_model_relations(
    query: LogicalQuery, model: Model, deployed_shape: Any, db: AsyncSession,
) -> tuple[LogicalQuery, Any]:
    """Admit the statement's physical model references before source routing."""
    import sqlglot
    from sqlglot import exp

    from shared.catalog_naming import build_catalog_name, jdbc_adapter_relation_name
    from src.rewrite.model_scope import physical_table_nodes, table_reference

    tree = None
    raw_sql = (query.raw_query or "").strip()
    if raw_sql:
        try:
            tree = raw_query_statement(query)
            tables = physical_table_nodes(tree)
        except Exception as exc:
            raise SemanticBindingError(
                f"Cannot validate table references for model {model.slug!r}; query rejected for safety."
            ) from exc
    elif query.cte_aliases:
        raise SemanticBindingError("Cannot validate CTE table references without SQL text.")
    else:
        # Structured requests carry relation names, with no SQL scope. Parse
        # their identifiers with the same grammar as FROM, including quoted dots.
        try:
            tables = [sqlglot.parse_one(name, into=exp.Table, read=query.input_dialect or "postgres")
                      for name in (query.from_tables or [])]
        except (sqlglot.errors.ParseError, sqlglot.errors.TokenError) as exc:
            raise SemanticBindingError("Cannot validate the requested model relation.") from exc

    if not tables:
        return dataclasses.replace(query, admitted_model_relations=()), tree

    slug = model.slug.lower()
    display = (getattr(model, "display_name", "") or "").lower()
    targets = {slug, str(model.id).lower()}
    aliases = {name.lower(): target.lower() for name, target in (query.relation_aliases or {}).items()}
    protocol_names = {name for name, target in aliases.items() if target in targets}
    adapter_names = {
        jdbc_adapter_relation_name(model.slug, str(table.get("alias") or ""))
        for table in (getattr(deployed_shape, "tables_by_id", {}) or {}).values()
    } - {""}
    supported = {slug, display, *adapter_names, *protocol_names} - {""}

    # JDBC publishes the tenant as its database and the project as the
    # model's schema. The public schema is its PostgreSQL compatibility name.
    schema_names = {"public"}
    catalog_names = set()
    if any(table.db or table.catalog for table in tables):
        if isinstance(model, Model) and "project" in inspect(model).unloaded:
            project_row = await db.get(Project, model.project_id)
        else:
            project_row = getattr(model, "project", None)
        project = getattr(project_row, "slug", None)
        session_info = getattr(db, "info", None)
        tenant = session_info.get("tenant_id") if isinstance(session_info, Mapping) else None
        if isinstance(project, str) and project:
            schema_names.add(project.lower())
        if isinstance(tenant, str) and tenant:
            catalog_names.add(tenant.lower())
            if isinstance(project, str) and project:
                catalog_names.add(build_catalog_name(tenant, project, model.slug).lower())

    # Compare physical catalogue references before rewriting protocol aliases.
    variant_names = {
        table.name.lower() for table in tables
        if isinstance(table.this, exp.Identifier) and table.name.lower().startswith(slug + "_")
    } - adapter_names
    if variant_names - supported or len(variant_names) > 1:
        from src.security.persona_gate import require_single_relation_persona

        persona_ids = await _load_persona_variant_ids(model.id, db)
        variant_personas = []
        for name in sorted(variant_names):
            suffix = name[len(slug) + 1:]
            if suffix in persona_ids:
                supported.add(name)
                variant_personas.append(persona_ids[suffix])
            elif name not in supported:
                raise SemanticBindingError(
                    f"Unknown model variant {name!r}. The model "
                    f"{model.slug!r} does not have a variant with suffix {('_' + suffix)!r}."
                )
        require_single_relation_persona(variant_personas)

    admitted: set[tuple[str, ...]] = set()
    rewrite_names = set()
    for table in tables:
        identity = table_reference(table)
        name = identity[-1] if identity and isinstance(table.this, exp.Identifier) else ""
        if name in aliases and name not in protocol_names:
            raise SemanticBindingError(f"Relation {table.name!r} does not target the requested model.")
        if name not in supported:
            raise SemanticBindingError(
                f"Unknown table {table.name!r} in FROM clause. Use the model name {model.slug!r} instead."
            )
        schema, catalog = identity[-2:-1], identity[-3:-2]
        if (len(identity) > 3 or (schema and schema[0] not in schema_names)
                or (catalog and catalog[0] not in catalog_names)):
            relation = ".".join(part.sql(dialect=query.input_dialect or "postgres") for part in table.parts)
            raise SemanticBindingError(
                f"Relation {relation!r} does not match the namespace of model {model.slug!r}."
            )
        alias = table.args.get("alias")
        if alias is not None and alias.columns:
            raise SemanticBindingError(
                "Column-alias lists on model tables are not supported. "
                "Select named model fields in a CTE or derived table before assigning column aliases."
            )
        # A display name alone retains its existing passthrough refusal.
        if name != display or name in {slug, *adapter_names, *protocol_names}:
            admitted.add(identity)
            rewrite_names.add(name)

    return dataclasses.replace(
        query,
        admitted_model_relations=tuple(sorted(admitted)),
        relation_aliases={name: str(model.id) for name in rewrite_names} | {
            name: target for name, target in (query.relation_aliases or {}).items()
            if name.lower() in protocol_names
        },
    ), tree


async def _load_model(model_id: str, db: AsyncSession) -> Model | None:
    result = await db.execute(
        select(Model)
        .options(selectinload(Model.project))
        .where(Model.id == model_id)
    )
    return result.scalar_one_or_none()


async def _load_persona_variant_ids(model_id: object, db: AsyncSession) -> dict[str, str]:
    """Resolve the model's published persona catalogue suffixes to row IDs."""
    result = await db.execute(
        select(Persona.slug, Persona.id).where(Persona.model_id == model_id)
    )
    return {slug.lower(): str(persona_id) for slug, persona_id in result.all() if slug}


def _query_read_names(
    query: LogicalQuery, model: Any, vocabulary: set[str], *, ast: Any = None,
    skip_root_having: bool = False,
) -> set[str]:
    """Model inputs, using the same scope/alias rules as containment.

    SQL text is authoritative when present: the flattened IR cannot distinguish
    a same-scope ORDER BY alias from a model column. Structured callers have no
    SQL scopes and retain their ordinary model-field references.
    """
    raw_sql = (getattr(query, "raw_query", None) or "").strip()
    if raw_sql:
        reads: set[str] = set()
        _validate_complex_sql_columns(
            query, model, vocabulary, reads=reads,
            collect_only=True, ast=ast, skip_root_having=skip_root_having,
        )
        return reads - {"*"}
    names = {
        *(getattr(query, "requested_measures", None) or []),
        *(getattr(query, "requested_dimensions", None) or []),
        *(getattr(query, "grain", None) or []),
        *([] if skip_root_having else (getattr(query, "having_columns", None) or [])),
        *(name for name, _direction in (getattr(query, "order_by", None) or [])),
        *(getattr(f, "dimension_name", None) for f in (getattr(query, "filters", None) or [])),
        *(getattr(p, "measure_name", None) for p in (getattr(query, "measure_filters", None) or [])),
        *(getattr(e, "inner_column", None) for e in (getattr(query, "select_expressions", None) or [])),
    }
    return {str(name).lower() for name in names if name}


async def _explicitly_hidden_columns(
    deployed_shape: Any, hidden_column_ids: set,
) -> tuple[set, set[str], set[str]]:
    """Split the hidden columns into the ones the modeller hid explicitly.

    A column hidden automatically as a dimension join key
    (``hidden_reason == "join"``) is curation only. Returns the explicitly
    hidden column ids (same id type as ``hidden_column_ids``), their lower-case
    physical names, and the physical names of every other column.
    """
    columns: list[tuple[Any, str, Any]] = []
    for raw_id, column in (getattr(deployed_shape, "columns_by_id", None) or {}).items():
        columns.append((raw_id, str(column.get("column_name") or "").lower(),
                        column.get("hidden_reason")))
    join_hidden = {str(column_id) for column_id, _name, reason in columns if reason == "join"}
    explicit_ids = {cid for cid in hidden_column_ids if str(cid) not in join_hidden}
    explicit_keys = {str(cid) for cid in explicit_ids}
    explicit_physical = {name for cid, name, _r in columns if name and str(cid) in explicit_keys}
    other_physical = {name for cid, name, _r in columns if name and str(cid) not in explicit_keys}
    return explicit_ids, explicit_physical, other_physical


def _validate_visible_field_names(
    query: LogicalQuery,
    model: Any,
    bindable_fields: list[Any],
    hidden_physical: set[str],
    other_physical: set[str],
    deployed_shape: Any,
    *,
    scoped: bool,
    ast: Any = None,
    skip_root_having: bool = False,
    hidden_names: set[str] | None = None,
) -> None:
    """Bind reads against the visible vocabulary when explicit hiding applies.

    A published field, including a hierarchy level, takes precedence over a
    physical name. A physical name shared by a visible and a hidden column
    cannot identify either column. ``hidden_names`` are names of explicitly
    hidden published fields whose backing column is not itself hidden.
    """
    physical = set(deployed_shape.physical_columns_all or ()) | other_physical
    vocabulary = ((physical - hidden_physical) | {
        str(field.name).lower() for field in bindable_fields if getattr(field, "name", None)
    }) - set(hidden_names or ())
    reads = _query_read_names(
        query, model, vocabulary, ast=ast, skip_root_having=skip_root_having,
    )
    if reads - vocabulary - {"__row_count"}:
        error_type = ScopedNamespaceBindingError if scoped else UndefinedColumnBindingError
        raise error_type("One or more requested columns are not available in this model.")


def _is_semantic_object_hidden(obj: object, hidden_column_ids: set) -> bool:
    """True when the field itself is hidden or its backing column is hidden."""
    if bool(getattr(obj, "is_hidden", False)):
        return True
    if not hidden_column_ids:
        return False
    source_column_id = getattr(obj, "source_column_id", None)
    if source_column_id is None:
        return False
    return source_column_id in hidden_column_ids
