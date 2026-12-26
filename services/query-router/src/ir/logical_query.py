"""
Internal Representation (IR) for all queries entering the router.

Every protocol's SQL (JDBC, MCP and the internal structured callers) produces a
LogicalQuery before routing begins; DAX is translated to SQL by the gateway.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Optional

from shared.semantic.binding_errors import SemanticBindingError

if TYPE_CHECKING:
    from shared.security.predicate_compiler import Principal
    from shared.source_updates import SourceInvalidation
    from shared.workload_binding import WorkloadCaller


@dataclass
class LogicalFilter:
    dimension_name: str
    operator: str   # eq | neq | gt | gte | lt | lte | in | not_in | between | like | not_like | is_null | is_not_null
    value: Any      # scalar, list (for IN), or tuple (for BETWEEN)
    # Bug-6383: LIKE/NOT LIKE escape character. Set (to "\\") by the JSON
    # filter contract when the pattern was produced by the ``contains`` /
    # ``notContains`` aliases, which backslash-escape wildcard metacharacters
    # in the user's search text. The renderer emits ``ESCAPE '<char>'`` so the
    # escape is portable across dialects (sqlglot transpiles it). Raw ``like``
    # patterns leave this None so their wildcards pass through unchanged.
    like_escape: Optional[str] = None
    # Persona default filters are part of the persona model query (SQL
    # generation rule 4). A later derivation, such as a period figure, may
    # add an outer filter. It must not lift this one off the inner scan.
    mandatory: bool = False
    # Compare the value's text form (CAST AS TEXT). Only a member search sets
    # it, so members of any type are found by their text; LIKE in a query
    # keeps PostgreSQL's typing.
    text_match: bool = False


@dataclass
class LogicalMeasurePredicate:
    """A typed predicate over a measure's grouped value.

    This stays separate from ``LogicalFilter`` so a measure condition cannot
    accidentally enter the row-level WHERE path. The binder replaces the
    producer-carried aggregation with the deployed measure metadata before
    either renderer consumes it.
    """

    measure_id: str
    operator: str
    value: Any
    effective_aggregation: str
    like_escape: Optional[str] = None


@dataclass
class SelectExpression:
    """A single item in the SELECT list with classification metadata."""
    raw_text: str                    # Original SQL text: "COUNT(1)", "SUM(revenue)"
    alias: Optional[str]             # AS alias if present
    classification: str              # "analytical" | "literal" | "passthrough"
    agg_function: Optional[str]      # "count", "sum", etc. (lowercased)
    inner_column: Optional[str]      # Column name inside aggregate, or None for literals
    inner_literal: Optional[str]     # "1", "*" for literal aggregates
    # Composable aggregate expression: a scalar composition of simple,
    # re-aggregatable aggregates (e.g. SUM(a)/SUM(b), CASE over SUMs). Stays
    # classification="passthrough" so the source rewriter / audit are unchanged,
    # but it is aggregate-ROUTABLE (the matcher does not bail on it). The
    # aggregate functions used are listed for the matcher's additivity gating.
    composable: bool = False
    agg_functions: list[str] = field(default_factory=list)
    # Bug-6969/5891: for an ordered-set percentile SELECT item
    # (``PERCENTILE_CONT/DISC(frac) WITHIN GROUP (ORDER BY col [ASC|DESC])``),
    # the parser's recogniser attaches the semantic quantile facts the pNN
    # suffix alone cannot carry: ``{"method": continuous|discrete, "direction":
    # asc|desc, "fraction_text": exact-decimal-str}``. None for every non-
    # percentile item and for ``MEDIAN`` (which the binder treats as continuous
    # p50 ASC). The binder reads this to build the QuantileRequest inventory that
    # the coverage proof gates; leaving it None keeps every existing consumer and
    # the query fingerprint byte-identical for non-percentile queries.
    quantile_meta: Optional[dict] = None
    # Per-node ``(inner_column, agg_function)`` pairs for a composable
    # expression. Carries the EXACT stat each aggregate node requested (e.g.
    # ``MAX(a)/MAX(b)`` -> ``[("a", "max"), ("b", "max")]``; ``COUNT(*)`` ->
    # ``("__row_count", "count")``) so the matcher can require the matching
    # stat column rather than falling back to the measure's default_agg.
    inner_aggregates: list[tuple[str, str]] = field(default_factory=list)

@dataclass
class ExpressionOccurrence:
    """One textual appearance of a non-column expression in the query.

    Spec §5.1. Captured by the parser during its existing AST traversal (never
    re-parsed from ``raw_query``). Repeated SELECT/GROUP BY/ORDER BY expressions
    that share one bound expression by fingerprint keep distinct occurrences so
    output order and aliases are preserved.

    Phase 1 is diagnostic-only: occurrences are captured and bound, but the
    router still source-routes any function-grain query. They carry no serving
    authority until the proof engine (later phases) consumes them.
    """
    occurrence_id: str
    role: str                        # GROUP_KEY | SELECT | WHERE_LEFT | WHERE_RIGHT | HAVING_KEY | ORDER_KEY
    raw_sql: str                     # exact rendered text of the selected AST node
    input_dialect: str               # dialect the raw_query was parsed with
    # sqlglot ``.dump()`` of the selected node — a JSON-serialisable structure
    # (a list of node records), NOT a bare dict. Retained as the captured-AST
    # producer contract so later phases bind against the query's own AST instead
    # of re-parsing raw_sql (spec §18). ``Any`` because .dump() returns a list.
    ast_json: Any
    output_alias: Optional[str] = None


# Valid ExpressionOccurrence.role values (spec §5.1). Kept as a frozenset so the
# parser and binder validate against one source of truth rather than free text.
EXPRESSION_ROLES: frozenset[str] = frozenset(
    {"GROUP_KEY", "SELECT", "WHERE_LEFT", "WHERE_RIGHT", "HAVING_KEY", "ORDER_KEY"}
)


@dataclass
class BoundColumnRef:
    """Stable physical column identity for a derived-expression leaf (spec §5.1).

    Uses model/table/column UUIDs and the deployed physical column identity,
    never a free-form name. Populated by the binder against the deployed
    snapshot.
    """
    model_id: str
    table_id: str
    column_id: str
    physical_column: str
    logical_name: Optional[str] = None
    # Canonical semantic identity already resolved by the persona-scoped binder.
    # Separate from physical serving lineage: an unacceleratable expression can
    # still read a valid model field and select its FactGroup through that field.
    dimension_id: Optional[str] = None
    measure_id: Optional[str] = None


@dataclass
class BoundDerivedExpression:
    """A function-grain expression bound to the deployed model snapshot.

    Spec §5.1. One per distinct expression fingerprint; ``occurrence_ids`` links
    back to every ``ExpressionOccurrence`` that produced it. A bindable but
    unproved expression is still valid for the source path — ``proof_rejection``
    explains why it is not acceleratable. Phase 1 populates the identity and
    lineage fields for diagnostics; the semantic-profile / determinism / totality
    fields are filled by the canonicaliser as later phases enrich the registry.
    """
    occurrence_ids: list[str]
    model_id: str
    canonical_sql: str
    expression_fingerprint: str
    inputs: list[BoundColumnRef] = field(default_factory=list)
    deployed_version_id: Optional[str] = None
    canonical_ast: Optional[dict] = None
    output_type: Optional[str] = None
    nullable: bool = True
    # SemanticContext is a structured dict in Phase 1 (source connector family,
    # timestamp type, semantic timezone, collation profile, NULL mode, sqlglot
    # profile hash, canonicalizer + registry versions). Kept as a dict here so
    # the IR does not depend on the shared canonicaliser's concrete type.
    semantic_context: dict = field(default_factory=dict)
    determinism: str = "UNKNOWN"     # IMMUTABLE | STABLE | VOLATILE | UNKNOWN
    totality: str = "UNKNOWN"        # TOTAL | GUARDED | MAY_ERROR | UNKNOWN
    supported_roles: set[str] = field(default_factory=set)
    # Stable DerivedReasonCode value (string) when the expression is bindable but
    # not acceleratable; None means "no rejection recorded yet". Never gates the
    # source path — purely diagnostic in Phase 1.
    proof_rejection: Optional[str] = None


@dataclass
class BoundGroupKeyProjection:
    """One bound SELECT projection of a group key (spec §3.4).

    Associates a parsed SELECT ordinal with the group key it projects, so the
    rewrite SELECT-walk reproduces every projection (including duplicates) under
    its own alias and the arity guard counts BOUND OUTPUT projections, not unique
    proof plans.
    """
    select_ordinal: int
    group_ordinal: int
    kind: str                                # EXPRESSION | PHYSICAL
    query_dimension_id: Optional[str] = None
    column_id: Optional[str] = None
    occurrence_id: Optional[str] = None
    key_id: Optional[str] = None             # dim:<uuid> for PHYSICAL
    output_alias: Optional[str] = None


@dataclass
class LogicalQuery:
    model_id: str
    protocol: str                           # jdbc | mcp | internal structured callers
    raw_query: str
    requested_measures: list[str]           # semantic measure names
    requested_dimensions: list[str]         # semantic dimension names in SELECT
    filters: list[LogicalFilter]
    grain: list[str]                        # dimensions in GROUP BY (drives aggregate matching)
    order_by: list[tuple[str, str]]         # [(field_name, "asc"|"desc")]
    limit: Optional[int]
    offset: Optional[int]
    query_fingerprint: str                  # SHA-256 (hex[:64]) of normalised structure
    select_star: bool = False               # True when query uses SELECT *
    # Bug-9899 / audit row A13: this explicit projection WAS a ``SELECT *``
    # over the model until a server-side expansion made it explicit (the
    # Named Query star expansion, shared/named_query/star_expansion.py). No
    # caller asked for these columns by name, so the persona allow-list gate
    # and the column-level-security gate must NARROW it exactly as they narrow
    # a star -- their DENY branches exist for a caller who named a field they
    # may not see, which is not what happened here. Never set from parsed SQL.
    star_expanded: bool = False
    select_expressions: list[SelectExpression] = field(default_factory=list)
    from_tables: list[str] = field(default_factory=list)  # Table names from FROM / JOIN
    relation_aliases: dict[str, str] = field(default_factory=dict)
    # Exact FROM identities admitted by the binder for this statement.
    admitted_model_relations: tuple[tuple[str, ...], ...] | None = None
    syntax_warnings: list[str] = field(default_factory=list)
    having_raw: Optional[str] = None        # Raw HAVING clause SQL text
    having_columns: list[str] = field(default_factory=list)  # Column names referenced in HAVING
    has_unresolvable_where: bool = False     # True when WHERE has predicates not representable as LogicalFilter
    has_unresolvable_order: bool = False     # True when ORDER BY has expressions not representable as (bare_column, direction)
    # F-003-11: ORDER BY names that are SELECT aliases of a non-column
    # (aggregate / expression). The aggregate rewriter must ORDER BY the
    # output alias, not a grain column of the same name.
    order_by_alias_names: set[str] = field(default_factory=set)
    has_distinct: bool = False               # True when query uses SELECT DISTINCT
    has_function_grain: bool = False         # True when GROUP BY contains function expressions (DATE_TRUNC, EXTRACT, etc.)
    has_complex_sql: bool = False            # True when query has CTEs, derived tables, window functions, or correlated subqueries
    has_window_functions: bool = False       # True when any query scope contains an OVER (...) expression
    nonstandard_functions: tuple[str, ...] = ()  # source-specific functions the statement calls (shared.semantic.standard_sql_functions)
    has_window_aggregate: bool = False       # True when an OVER (...) expression wraps an aggregate function
    cte_aliases: list[str] = field(default_factory=list)  # CTE alias names (WITH x AS ...)
    # Sqlglot dialect the raw_query was parsed with. The rewriter's
    # raw-AST re-parses must use the same dialect or identifier quoting
    # (``"x"`` in Postgres vs string literals in BigQuery) shifts under
    # them. Defaults to ``postgres`` — the canonical internal dialect.
    input_dialect: str = "postgres"
    # Trusted drill-only join path selected by semantic_builder after curation
    # validation. This is not parsed from raw SQL so external SQL comments
    # cannot influence semantic join selection.
    drill_join_path_ids: list[str] = field(default_factory=list)
    # Trusted internal leaf drill: prove the selected physical joins preserve
    # each measure value row before execution. Never accepted from SQL/body.
    drill_detail_rows: bool = False
    # Derived-grain routing (spec §5.1, Phase 1). Typed capture of every
    # non-column expression occurrence (GROUP BY / SELECT / WHERE / HAVING /
    # ORDER) alongside the existing ``has_function_grain`` boolean, which is
    # retained as the compatibility/fallback signal. Empty for ordinary queries,
    # so the fingerprint and every existing consumer are byte-identical when no
    # function grain is present.
    expression_occurrences: list[ExpressionOccurrence] = field(default_factory=list)
    # Bug-7359 / F-003-08: recognized time-period grains from GROUP BY.
    # Each entry is (unit, column_name). DATE_TRUNC units are bare
    # ('month', 'year', 'quarter', …). EXTRACT(month|year|quarter FROM col)
    # is stored as ('extract_month', col) so fingerprints and rewrite stay
    # distinct from DATE_TRUNC (spec I11). Non-empty ONLY when ALL
    # function-grain GROUP BY items are recognized — if any item is
    # unrecognized, this stays empty and the query falls through to source
    # via has_function_grain passthrough.
    time_period_grains: list[tuple[str, str]] = field(default_factory=list)
    # Bug-9824: structured grouped-value predicates. These are rendered after
    # GROUP BY (or against a stored aggregate column at exact grain).
    measure_filters: list[LogicalMeasurePredicate] = field(default_factory=list)
    # Bug-9864: rollup-lattice grouping sets. NOT parsed from the raw SQL --
    # ``GROUP BY GROUPING SETS`` in client SQL is still complex SQL and still
    # routes to passthrough. This field carries the STRUCTURED lattice the XMLA
    # gateway asks for on ``ExecuteRequest.grouping_sets``: each entry is a list
    # of semantic dimension names that MUST be a subset of ``grain``, and the
    # source rewriter renders one ``GROUP BY GROUPING SETS ((...), ...)`` plus a
    # ``GROUPING(<expr>)`` marker per grain column instead of a plain GROUP BY.
    #
    # Expressing the lattice here rather than in the client SQL is what keeps
    # rule 4 true: the router still forms the persona model query (bind, persona
    # gate, default filters, CLS, RLS) exactly as for the per-grain queries this
    # replaces, and the lattice is layered on top of it at emission time. A
    # grouping-sets request is source-only (``force_route="source"``); aggregate
    # and pocket serving of a lattice is a later enhancement.
    grouping_sets: Optional[list[list[str]]] = None
    # Bug-9740: SELECT items that are TRULY bare columns (``exp.Column`` at the
    # top of the select item, not a column buried inside an expression) AND are
    # NOT in the GROUP BY grain. The parser already computes this set for the
    # strict JDBC GROUP BY gate; publishing it lets the BINDER — the only stage
    # that knows whether such a name is a model MEASURE — decide the projection
    # correctly. A bare measure name in a grouped query means "this measure at
    # its ``default_agg`` over the grain" (what ``SELECT *`` already does); a
    # bare measure name in an UNGROUPED query means the raw value column (what
    # drill-through leaf detail relies on). Without this list the binder cannot
    # tell a bare projection apart from a measure column referenced inside an
    # arithmetic/CASE expression, whose passthrough rendering must not change.
    # Empty for structured callers (no explicit GROUP BY) and for ungrouped SQL.
    ungrouped_bare_columns: list[str] = field(default_factory=list)
    # Bug-9911: True when the JDBC strict GROUP BY gate saw truly bare,
    # ungrouped names next to an explicit aggregate in a GROUPED query and
    # deferred the decision to the binder. The binder serves each such name
    # that resolves to a measure at its default aggregation (Bug-9740) and
    # refuses the query when any of them resolves to anything else.
    group_by_gate_deferred: bool = False
    # Bug-10625: ``GROUP BY ()`` -- aggregate to one row (empty grain).
    explicit_empty_grouping: bool = False
    # Phase 2: values resolved by the existing deployed model-parameter
    # authority before parsing.  Stored in runtime receipts as typed request
    # evidence; never reconstruct them from raw SQL after parsing.
    resolved_parameters: dict[str, Any] = field(default_factory=dict)
    # Internal composed-query preparation marker.  It is populated only after
    # a pinned semantic-program operand has proved its fact-group identity; the
    # ordinary public query contract never accepts this value from a client.
    # The snapshot guard uses it to admit one declared child to the existing
    # binder/router path without weakening the unselected multi-group refusal.
    composed_fact_group_id: Optional[str] = None
    # The fact group the caller chose for this model. It bounds the prepared
    # namespace before user binding and resolves shared dimension names. It is
    # not a serving proof: the complete governed query still proves the group.
    requested_fact_group_hint: Optional[str] = None
    # A non-executing home-model bind may resolve shared dimensions before
    # composition has selected any operand FactGroups.
    bind_composed_dimensions: bool = False
    # False when ``raw_query`` is a text for the query history, not SQL.
    raw_query_is_sql: bool = True


@dataclass(frozen=True)
class OutputMeasure:
    """Presentation metadata for one measure resolved by governed binding."""

    measure_id: str
    measure_name: str
    format: str | None


@dataclass
class SourceRenderEvidence:
    """Request-local observations shared by render copies of a bound query.

    None means the final source/raw render has not proved its table set. The
    selected table identities belong to the SQL produced by that render; the
    execution source is chosen from them before source I/O.
    """

    join_ids: Optional[list[str]] = None
    default_aggregation_measure_ids: list[str] = field(default_factory=list)
    rendered_source_tables: Optional[dict[Any, Any]] = None
    rendered_sql: Optional[str] = None
    period_composition: Any = None
    canonical_sql: str | None = None
    rendered_dialect: Optional[str] = None
    # Renderers publish pre-injection SQL. Only a verified live-security
    # transform may promote that SQL to post-injection evidence.
    rendered_security_stage: Optional[Literal["pre_injection", "post_injection"]] = None
    output_measures: dict[str, OutputMeasure] | None = None
    output_dimensions: dict[str, str] | None = None


@dataclass
class BoundHavingColumns:
    """Model inputs of an ordinary HAVING, keyed by their bound field names."""

    dimensions: dict[str, Any] = field(default_factory=dict)
    measures: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BoundOrderTarget:
    """How one ORDER BY column reference resolved against the persona surface."""

    kind: Literal["output_alias", "dimension", "measure", "unresolved"]
    name: str


@dataclass
class BoundOrderColumns:
    """Persona-scoped ORDER BY binding shared by binder, dependencies and renderer."""

    dimensions: dict[str, Any] = field(default_factory=dict)
    measures: dict[str, Any] = field(default_factory=dict)
    raw_column_targets: tuple[BoundOrderTarget, ...] | None = None
    order_by_targets: tuple[BoundOrderTarget, ...] = ()
    bound_raw_order: Any = None


@dataclass
class BoundQuery:
    """LogicalQuery after all names are resolved against the semantic model."""
    logical_query: LogicalQuery
    model: Any                              # shared.db.models.Model ORM object
    resolved_measures: list[Any]            # Measure ORM objects
    resolved_dimensions: list[Any]          # Dimension ORM objects
    resolved_filters: list[LogicalFilter]   # filters with verified dimension names
    resolved_dimensions_by_name: dict[str, Any] = field(default_factory=dict)
    # The binder's approved measure identities, including for complex statements
    # whose per-name projection lists are empty. Relation generation must never
    # reconstruct that namespace from the full deployed model.
    resolved_measures_by_name: dict[str, Any] = field(default_factory=dict)
    # Bug-5546: logical dimension name -> source-column data type (e.g. "INT64").
    # Resolved by the binder (which has the DB session) so the SYNCHRONOUS
    # aggregate rewriter can type WHERE literals correctly — the aggregate route
    # has no DB access of its own, so without this it renders int filters as
    # string literals (INT64 = STRING → BigQuery 400).
    dim_type_by_name: dict[str, str] = field(default_factory=dict)
    has_passthrough_expressions: bool = False
    # Semantic objects (dims/measures) the query references that are
    # currently marked ``is_invalid=True``. The router skips the
    # aggregate matcher when this list is non-empty and falls back to
    # the source path, then records a ``query_fallback`` alert so the
    # modeler knows an end-user query hit a broken object.
    uses_invalid_objects: list[tuple[str, str]] = field(default_factory=list)
    persona_narrowed_star: bool = False
    allowed_physical_columns: set[str] = field(default_factory=set)
    complex_projection_names: set[str] = field(default_factory=set)
    # Bug-10457: complex-SQL passthrough only — the lower-cased column names the
    # containment walk proved each scope reads (model field or modelled physical
    # column names). None when not complex SQL, or when the statement reads
    # through a star, whose columns cannot be enumerated. AI-disclosure lineage
    # is derived from it; it grants no access.
    complex_sql_reads: frozenset[str] | None = None
    # Bug-5488: canonical model DIMENSION names referenced ONLY inside an
    # unresolvable WHERE predicate (a function-wrapped or OR-compound shape
    # that the parser's strict ``_extract_filters`` cannot turn into a
    # ``LogicalFilter``). The binder collects these by walking the raw WHERE
    # AST so the source rewriter can load their physical columns and join
    # their tables even though they never appear in ``resolved_filters``,
    # SELECT, or ORDER BY. Kept separate from ``resolved_filters`` so it does
    # NOT feed the aggregate/pocket matchers, miss-log fingerprint, security
    # audit, or rendered WHERE — only the source-path column/table collection.
    # Dimensions only: a measure referenced solely in the WHERE cannot be
    # resolved by the source path's dimension-backfill, so it is excluded (see
    # ``_collect_where_referenced_fields``).
    where_referenced_dimensions: set[str] = field(default_factory=set)
    # Derived-grain routing (spec §5.1, Phase 1). One BoundDerivedExpression per
    # distinct expression fingerprint captured in the LogicalQuery. Diagnostic
    # only in Phase 1: populated by the binder for explain/telemetry, and it does
    # NOT change the ``has_passthrough_expressions`` decision. Empty for ordinary
    # queries.
    bound_derived_expressions: list[BoundDerivedExpression] = field(default_factory=list)
    # Bug-6969/5891, spec §4.1/§5.1. The complete semantic quantile inventory:
    # one QuantileRequest per quantile the query READS — SELECT ordered-set
    # percentiles and MEDIAN (from ``quantile_meta``), AND bare measures whose
    # ``default_agg`` is a quantile stat (origin=measure_default), so a stored
    # ``m__pNN`` column read via the plain (measure, stat) path is ALSO
    # coverage-proof-gated under enforce (Fable R2 MEDIUM-1 — the I8 hole). An
    # explicit aggregation over such a measure overrides its default_agg and is
    # NOT inventoried. Populated by the binder. Empty for every non-quantile
    # query, so the matcher's coverage-proof branch is only entered when a stored
    # quantile could be served. Typed as ``Any`` list to avoid an IR import cycle
    # with shared.quantile_contracts.
    quantile_requests: list[Any] = field(default_factory=list)
    # Derived-grain serving (spec §3.4): one BoundGroupKeyProjection per bound
    # group-key SELECT projection (incl. duplicates). Empty for ordinary queries
    # (no derived expression), so every existing consumer is byte-identical.
    # Populated by the binder against the deployed snapshot; consumed only by the
    # derived-serving request builder, proof engine and exact rewrite.
    bound_group_key_projections: list[BoundGroupKeyProjection] = field(default_factory=list)
    # Bug-7981: request-selected immutable deployed snapshot authority. Source
    # and raw rewriting must use this same shape for the physical join graph;
    # they must not independently resolve a version row that a concurrent
    # backward revert may delete after binding. Appended to preserve the
    # positional constructor contract for older integrations and fixtures.
    deployed_shape: Any = None
    # Bug-9824: measure predicates bound to stable deployed measure metadata.
    # Appended so older positional BoundQuery fixtures retain their contract.
    # Renderers consume these as HAVING, never as source-row WHERE.
    resolved_measure_filters: list["BoundMeasurePredicate"] = field(default_factory=list)
    # Filter-only dimensions are intentionally absent from
    # ``resolved_dimensions`` (which describes the projected surface), but
    # they remain part of the governed query.  Keep their canonical ORM
    # objects available to security and receipt rehydration so a predicate
    # cannot evade CLS by not appearing in SELECT.
    resolved_filter_dimensions_by_name: dict[str, Any] = field(default_factory=dict)
    # P4.1: request freshness mode (CURRENT default). Appended for positional
    # BoundQuery fixture compatibility. Parsed at the HTTP boundary; matchers
    # read it through evaluate_requested_freshness.
    requested_freshness: Any = None
    # Bug-10929: backing ids (column or user-defined attribute, as strings) of
    # the dimensions on the calling persona's own surface, published by the
    # persona gate after it narrowed that surface. None when no persona
    # applies. A measure's default date dimension binds over this surface: a
    # date outside it cannot drive a semi-additive behaviour for that caller.
    persona_date_surface: Optional[frozenset[str]] = None
    persona_display_surface: Optional[frozenset[str]] = None
    # Ids (as strings) of the dimensions on the calling persona's own surface,
    # published by the persona gate together with ``persona_date_surface``.
    # None when no persona applies. Field compatibility suggests dimensions
    # from this surface only; it decides no availability of its own.
    persona_dimension_surface: Optional[frozenset[str]] = None
    # Bug-13074: ids (as strings) of the model columns column security
    # withholds from the calling persona, published by the CLS owner on the
    # persona surface. The scoped model is SELECT <every other column> FROM
    # <model>; a calculated measure aggregating a withheld column does not
    # exist in it. None when no column restriction applies.
    persona_withheld_columns: Optional[frozenset[str]] = None
    # Bug-10950 / Bug-10951: each time variant's date (its base measure's
    # default date dimension) and period hierarchies, resolved once by the
    # source rewrite over the caller's persona-scoped model
    # (``rewrite.variant_date``). None until resolved.
    variant_axes: Optional[dict] = None
    # Names of the time comparisons a statement uses and does not show: named
    # only in a grouped-value condition (HAVING, a measure filter) or a sort
    # key. The source rewrite adds them to ``resolved_measures``
    # (``rewrite.variant_date.with_unshown_time_comparisons``) so they are
    # calculated like a shown one, and keeps them out of the answer's columns.
    unshown_measure_names: frozenset = frozenset()
    # dataclasses.replace keeps the same observation owner while changing only
    # render-local fields. A separately bound request gets its own instance.
    source_evidence: SourceRenderEvidence = field(default_factory=SourceRenderEvidence)
    # The authenticated policy subject used by governed selection. Workload
    # revalidation reuses this context; it never substitutes its service caller.
    workload_principal: Optional[Principal] = None
    # Credential-free authenticated context. Policy roles alone cannot
    # reproduce persona grants.
    workload_caller: Optional[WorkloadCaller] = None
    completed_model_derivation: bool = False
    # Output name -> the aggregate the caller wrote around a time comparison,
    # for a value that is more than one plain statistic of the measure
    # (``rewrite.comparison_in_statement``).
    written_aggregates: dict[str, Any] = field(default_factory=dict)
    binding_surface: BoundQuery | None = None
    resolved_having: BoundHavingColumns | None = None
    bare_measure_inputs: dict[str, Any] = field(default_factory=dict)
    aggregate_measure_inputs: dict[str, Any] = field(default_factory=dict)
    # Each spelling of a dimension aggregated in this query (COUNT(DISTINCT d),
    # MIN(source_column)) and the query-local measure the binder bound it to.
    # Kept apart from aggregate_measure_inputs: it is not a model measure.
    aggregated_dimension_inputs: dict[str, Any] = field(default_factory=dict)
    resolved_order: BoundOrderColumns | None = None
    # Ordinary dimension and raw measure references, keyed by query spelling.
    resolved_dimension_ids: dict[str, tuple[str, bool]] = field(default_factory=dict)


def bound_dimension_identity(dimension: Any) -> tuple[str, bool]:
    """Identify a bound dimension in its dimension or raw measure namespace."""
    return str(dimension.id), bool(getattr(dimension, "is_measure_as_dimension", False))


def bound_dimension_names(bound_query: BoundQuery) -> dict[str, str]:
    """Map ordinary grouping and projection references to their bound names."""
    ids = getattr(bound_query, "resolved_dimension_ids", None) or {}
    if not ids:
        return {}
    names = {
        bound_dimension_identity(dim): dim.name for dim in bound_query.resolved_dimensions
        if getattr(dim, "id", None) is not None
    }
    return {spelling: names[field_id] for spelling, field_id in ids.items() if field_id in names}


def aggregate_requested_grain(bound_query: BoundQuery) -> set[str]:
    """The grain an aggregate must hold to answer the query.

    The GROUP BY names (never every selected dimension); with SELECT DISTINCT
    and no GROUP BY, the selected dimensions; plus the date column under each
    DATE_TRUNC time-period grain. The aggregate matcher, the aggregate
    rewriter and the exactness validator all read the grain from here.
    """
    logical = bound_query.logical_query
    grain = set(logical.grain)
    if not grain and getattr(logical, "has_distinct", False):
        grain = {d.name for d in bound_query.resolved_dimensions}
    grain.update(column for _unit, column in getattr(logical, "time_period_grains", None) or [])
    return grain


def is_exact_aggregate_grain(
    bound_query: BoundQuery,
    aggregate_grain: set[str],
    requested_grain: set[str],
    logical_to_aggregate_grain: dict[str, str] | None,
) -> bool:
    """Whether the aggregate's rows are already at the query's grain.

    The requested names are mapped onto this aggregate's grain names and
    compared as raw sets, so an aggregate holding two names for one canonical
    dimension is not exact. A DATE_TRUNC time-period query is never exact: it
    regroups the aggregate's per-date rows by period.
    """
    if getattr(bound_query.logical_query, "time_period_grains", None):
        return False
    mapping = logical_to_aggregate_grain or {}
    return set(aggregate_grain) == {mapping.get(name, name) for name in requested_grain}


@dataclass
class BoundMeasurePredicate:
    """A measure predicate after binding to deployed measure metadata."""

    measure_id: str
    measure_name: str
    operator: str
    value: Any
    effective_aggregation: str
    value_type: Optional[str] = None
    like_escape: Optional[str] = None
    measure: Any = None


@dataclass
class RouteDecision:
    route_type: str                         # pocket | aggregate | source
    rewritten_query: str
    reason: str
    aggregate_id: Optional[str] = None
    pocket_id: Optional[str] = None
    # When the pocket matcher is invoked but does not produce a match,
    # this carries the specific reason (e.g. flag_disabled, no_candidates,
    # fingerprint_mismatch, predicate_mismatch, passthrough). Surfaced
    # in route_logs so Diagnostics can show why the pocket path was skipped.
    pocket_skipped_reason: Optional[str] = None
    aggregate_skipped_reasons: Optional[list[str]] = None
    security_rules_applied: Optional[list[dict]] = None
    # F-27: Resolved dialect of ``rewritten_query`` — for an aggregate route
    # this is the aggregate TARGET connection's dialect (where the aggregate
    # table lives); for source/pocket routes it is the source dialect. Passed
    # through so downstream rewriter calls can skip the redundant DB lookup.
    target_dialect: Optional[str] = None
    # F-006-01: Resolved dialect of the SOURCE connection. The missing-relation
    # fallback re-rewrites the query for the SOURCE (not the cache target) and
    # executes it against the source connection, so it must transpile in the
    # source dialect — using ``target_dialect`` would emit (e.g.) PostgreSQL
    # quoting against a BigQuery/Spark source for a cross-database aggregate.
    # Defaults to ``target_dialect`` when unset (same-database deployments).
    source_dialect: Optional[str] = None
    # Bug-5195: the aggregate object whose hit_count should be credited AFTER
    # successful execution. The router sets this instead of crediting at route
    # time (pre-execution) so that only queries that actually execute against
    # the aggregate are counted. The caller must call
    # ``record_aggregate_hit(pending_hit_credit, db)`` after the query
    # succeeds, and MUST NOT credit on execution failure.
    pending_hit_credit: Any = None
    # Bug-7038 / codex R1: when the aggregate route was chosen under active
    # RLS (Bug-7033), the compiled predicate is carried here so the
    # missing-table fallback (execute_with_observation) can re-inject the
    # security predicate into the fallback source SQL. Without this, a
    # missing aggregate table causes the fallback to serve unfiltered rows.
    security_compiled: Any = None
    # Bug-8455 (pocket) / Bug-8457 (aggregate): the ADMISSION-time generation
    # stamp of the cache artifact this decision was proved against — an
    # ``ArtifactGeneration`` (status, active_refresh_run_id,
    # physical_table_name, target_schema, target_id) captured from the exact
    # ORM row the matcher admitted.
    #
    # An artifact's physical table is reused in place across refreshes, so a
    # route names a TABLE, not a GENERATION of it. Without this field the
    # execution-time guard can only re-prove whatever is LIVE, which is a
    # strictly weaker statement: the matcher's own admission proofs (the
    # pocket's ``query subset-of pocket`` containment, the aggregate's
    # grain/measure coverage) are NOT re-run at execution time, so a definition
    # edit plus a complete refresh landing inside the routing tail would be
    # accepted and the query served from a row population the admission proof
    # never covered. Carrying the stamp makes that case detectable.
    #
    # ``None`` on a source/raw route and on duck-typed decisions built by
    # internal callers; the guards treat ``None`` as "no binding available" and
    # fall back to the Bug-8392 live-only re-proof rather than losing
    # acceleration. Typed ``Any`` to avoid an IR import cycle with the routing
    # package.
    admitted_generation: Any = None
    # Bug-8788: suppress the miss-log row when the caller explicitly chose
    # source. ``force_route="source"`` is a deliberate bypass of
    # acceleration — logging it as a "miss" feeds the optimizer false
    # BUILD evidence and wastes storage/CPU on shapes the user wants live.
    log_miss: bool = True
    # Bug-8800: the grain the matcher requires, so the miss-log
    # telemetry stores the same set the matcher used (required_grain | filter_dims,
    # with DISTINCT fallback + DATE_TRUNC substitution).  Only set on source
    # decisions arriving from the aggregate matcher; None everywhere else, making
    # the existing log_query_miss derivation the fallback.
    required_grain: list[str] | None = None
    # Whether the matcher required exactly an aggregate's grain; set beside
    # ``required_grain`` on decisions reached after the matcher ran.
    requires_exact_grain: bool | None = None
    grouped_grain: list[str] | None = None
    required_statistics: list[tuple[str, str]] | None = None
    # F-004-05: filter dimension names the matcher could not cover. Empty on HIT.
    filter_columns_missing: list[str] = field(default_factory=list)
    # On an admitted aggregate or pocket route: the aggregate matcher's codes
    # and missing filter columns for the candidates that could not serve. They
    # stay off the public fields above, so a successful hit is not reported as
    # a miss; the execution-time source fallback (routes.py) records them with
    # its own code if the admitted artifact cannot be read.
    admission_skipped_reasons: list[str] = field(default_factory=list)
    admission_filter_columns_missing: list[str] = field(default_factory=list)
    # Phase 2: immutable runtime answer receipt published after the analytical
    # work and observation have completed.  Appended so every existing route
    # decision constructor remains source-compatible; the success boundary
    # fills this only after the receipt store commits.
    receipt_id: Optional[str] = None
    # One durable execution step for this answer. Phase 2 has one step per
    # ordinary analytical acknowledgement; later composition may reference
    # several child steps without changing this existing decision object.
    step_id: Optional[str] = None
    # The model's source routing identity (``ArtifactSourceBuildBinding``),
    # captured once before a composite operand is looked up or executed. It is
    # part of the operand's working-table key, so a table read from one database
    # is never reused after the source is re-pointed or its endpoint edited.
    source_binding: Any = None
    # The model's data epoch (``Model.data_epoch``, bumped by every data refresh),
    # captured with ``source_binding``: a working table built before a refresh is
    # never reused after it (T20-DEEP-AUDIT F05).
    model_data_epoch: Optional[int] = None
    source_invalidation: SourceInvalidation | None = None
    # Set by the period owner when a time comparison's counterpart period
    # could not be matched, so some comparison cells are empty. Consumers read
    # this field, never the explanation written into ``reason``.
    comparison_unavailable: bool = False
    # Set after an aggregate or pocket scan: the ``ServedGeneration`` (stamp and
    # successful refresh time) read in the statement that proved the scanned
    # generation unchanged. The answer reports this refresh time, never one read
    # later, when a newer build may already be live. ``None`` before execution.
    served_generation: Any = None
    # The normalised connector of the connection a source route executed on,
    # recorded where execution resolves that connection. Execution evidence
    # reports it; the source row's stored ``source_type`` is only a copy.
    executed_source_kind: Optional[str] = None


@dataclass
class PocketMatchResult:
    """Outcome of `find_best_pocket`.

    Either `pocket` is set (match), or `skipped_reason` is set (skip). The
    reason is a short enum string consumed by the router + logger.
    """
    pocket: Any = None
    skipped_reason: Optional[str] = None


class InvalidBetweenBoundsError(SemanticBindingError):
    """A structured BETWEEN filter needs exactly two bounds."""

    error_type = "invalid_between_bounds"

    def __init__(self) -> None:
        super().__init__("A BETWEEN filter requires exactly two bounds. Provide a lower and an upper bound.")


class UndefinedColumnBindingError(SemanticBindingError):
    """An ordinary SELECT name is absent from the prepared model surface."""

    sqlstate = "42703"


class MeasureUndefinedAtGrainError(SemanticBindingError):
    """A time-variant measure has no period at the grain of this query.

    A prior-period or period-to-date figure is calculated for a period. When
    the grouping holds no period of the measure's date (a grand total, or a
    subtotal above the time level) the measure has no value there. That is a
    property of the measure at this grain, not a fault of the query and not a
    security decision: binding, the persona gate, column security and row
    security have all passed before the rewrite raises this.

    ``measures`` names the measures concerned, so a caller that serves several
    grains (the XMLA subtotal rows) can leave those cells empty and still serve
    the other measures. A caller that asked for one grain reports the message.

    ``cause`` says which of the four situations this is. It is the only thing
    a caller may decide on; the message is for people.
    """

    error_type = "measure_undefined_at_grain"

    # The report holds no period of the measure's date, neither a field nor a
    # filter.
    NO_PERIOD = "no_period_on_report"
    # The report holds a period, and the hierarchy it belongs to has no level
    # of the comparison's unit at or above the level shown (the report is
    # above the comparison's level, or the hierarchy has no such level).
    NO_COMPARISON_LEVEL = "no_comparison_level"
    # A row of the report holds several members of the hierarchy (a month
    # shown without its year).
    SEVERAL_PERIODS_PER_ROW = "several_periods_per_row"
    # A filter chooses periods that give this comparison no defined set.
    PERIOD_SELECTION_UNDEFINED = "period_selection_undefined"
    CAUSES = frozenset({
        NO_PERIOD, NO_COMPARISON_LEVEL, SEVERAL_PERIODS_PER_ROW,
        PERIOD_SELECTION_UNDEFINED,
    })

    def __init__(
        self, message: str, measures: "tuple[str, ...] | list[str]", *, cause: str,
    ):
        if cause not in self.CAUSES:
            raise ValueError(f"Unknown cause {cause!r} for a measure with no value at this grain.")
        super().__init__(message)
        self.measures: tuple[str, ...] = tuple(measures)
        self.cause = cause


class ScopedNamespaceBindingError(SemanticBindingError):
    """A requested name is outside a previously prepared persona surface."""


class UnsupportedMeasurePredicateError(SemanticBindingError):
    """Raised when a measure predicate cannot be safely grouped and served."""


class ModelNotDeployedError(SemanticBindingError):
    """Raised when a query targets a model whose deployed_version_id is None.

    Subclasses SemanticBindingError so existing ``except SemanticBindingError``
    clauses keep catching it (route_handlers still short-circuit before the
    router / executor run), while handlers that want to return HTTP 409 can
    match this more specific type first.
    """


class DeployedSnapshotUnavailableError(SemanticBindingError):
    """Raised when a model HAS a deploy pointer but its deployed snapshot is
    unusable (missing version row, non-dict snapshot, or empty semantic shape).

    F-013-05 / F-003-03 / F-001-02 (Bug-7979): the deployed snapshot is the sole
    runtime semantic authority. A DEPLOYED model whose snapshot cannot be
    resolved must FAIL CLOSED with a typed unavailable/corrupt-deployment error —
    it must NEVER silently fall back to live/draft metadata, because that would
    expose undeployed fields/definitions to BI clients as if they were deployed.

    Handlers map this to HTTP 409 with ``DEPLOYED_SNAPSHOT_INVALID`` to
    distinguish it from ``ModelNotDeployedError`` (no deploy pointer).

    Subclasses ``SemanticBindingError`` so existing ``except SemanticBindingError``
    clauses keep short-circuiting the pipeline before the router/executor run.
    """


class UnsupportedComposedQueryError(SemanticBindingError):
    """Raised while composed fact-group execution is not yet available.

    Phase 1 can publish the complete declaration in the immutable snapshot,
    but the existing one-fact execution path must not interpret a snapshot with
    several fact groups as if it had one population.  The later composition
    phase removes this bounded refusal after it supplies exact semantics.
    """


class TextKeyComparisonUnavailableError(UnsupportedComposedQueryError):
    """The working database cannot reproduce the bound sources' key comparison."""

    def __init__(self, column: str, source_names: list[str]):
        sources = " and ".join(f'"{name}"' for name in sorted(source_names, key=str.casefold))
        super().__init__(
            f'The combined report cannot match or order "{column}" using the comparison rules of '
            f'{sources or "its sources"}. Ask the modeller to give the key one spelling across '
            "the sources or use one shared list."
        )


class MeasureDimensionsUnavailableError(UnsupportedComposedQueryError):
    """Measures asked by dimensions they do not go with; one fixed sentence."""

    error_type = "measures_not_available_by_dimensions"

    def __init__(self, pairs: list[tuple[str, str]], model_name: str):
        self.pairs = tuple(sorted(set(pairs), key=lambda pair: (pair[0].casefold(), pair[1].casefold())))
        measures = sorted({m for m, _d in self.pairs}, key=str.casefold)
        dimensions = sorted({d for _m, d in self.pairs}, key=str.casefold)
        super().__init__(
            f"The measures {', '.join(measures)} are not available by the dimensions "
            f"{', '.join(dimensions)} in model {model_name}."
        )


class ResultTooLargeError(RuntimeError):
    """Raised when result row count exceeds MAX_RESULT_ROWS."""


class NoAggregateMatchError(Exception):
    """Raised when force_route=aggregate/pocket but no fast-path exists."""


class UnsupportedSQL(ValueError):
    """Raised for SQL constructs that cannot be executed without changing results."""

    sqlstate = "0A000"


class CrossModelNotResolvedError(Exception):
    """Raised when a request uses a cross-model measure in an unsupported operation.

    A plain request for the measure is answered as a composite measure before
    binding. An operation that has no composite form, for example a filter on
    the measure's value, reaches the plain binding path and is refused here.
    """
    def __init__(self, measure_slug: str, source_model_id: str) -> None:
        super().__init__(
            f"Measure '{measure_slug}' is a cross-model measure: it takes its value from model "
            f"{source_model_id} in this project. This request uses it in an operation that is not "
            "supported for a cross-model measure, for example a filter on its value. "
            "Remove that operation and request the measure again."
        )
        self.measure_slug = measure_slug
        self.source_model_id = source_model_id


_RAW_PARSE_ATTR = "_raw_query_parse"


def _raw_query_dialect(query: Any) -> str:
    dialect = getattr(query, "input_dialect", None) or "postgres"
    return "postgres" if dialect == "postgresql" else dialect


def retain_raw_query_statement(query: LogicalQuery, statement: Any) -> None:
    """Keep the accepted statement for readers of this exact text and dialect."""
    query.__dict__[_RAW_PARSE_ATTR] = (query.raw_query, _raw_query_dialect(query), [statement])


def set_history_text(query: LogicalQuery, text: str) -> None:
    """Give a structured request the text that the query history shows for it.

    The text is a label and may be cut at any character, so no reader may parse
    it: ``raw_query_statements`` answers with a statement that selects nothing.
    """
    query.raw_query = text
    query.raw_query_is_sql = False


def raw_query_statements(query: Any) -> list[Any]:
    """The parsed statements of ``query.raw_query``, as fresh copies.

    One request parses its text once: the parse is kept on the query object
    together with the exact text and dialect it was made from, and is used
    again only while both are unchanged. A step that replaces ``raw_query``
    therefore gets a fresh parse, never a tree of the old text. The parse is
    a plain attribute, not a dataclass field, so ``dataclasses.replace`` and
    ``asdict`` never carry it to another query. Raises exactly what
    ``sqlglot.parse`` raises; a failure is not kept.
    """
    import sqlglot

    if getattr(query, "raw_query_is_sql", True) is False:
        return [sqlglot.exp.Null()]
    text = query.raw_query
    dialect = _raw_query_dialect(query)
    kept = query.__dict__.get(_RAW_PARSE_ATTR)
    if kept is None or kept[0] != text or kept[1] != dialect:
        kept = (text, dialect, sqlglot.parse(text, read=dialect))
        query.__dict__[_RAW_PARSE_ATTR] = kept
    return [statement.copy() if statement is not None else None for statement in kept[2]]


def raw_query_statement(query: Any, *, parse=None) -> Any:
    """Return a fresh tree, using the caller's parser only for uncached text."""
    if parse is not None and getattr(query, "raw_query_is_sql", True) is not False:
        dialect = _raw_query_dialect(query)
        kept = query.__dict__.get(_RAW_PARSE_ATTR)
        if kept is None or kept[:2] != (query.raw_query, dialect):
            statement = parse(query.raw_query, read=dialect)
            retain_raw_query_statement(query, statement)
    statements = [statement for statement in raw_query_statements(query) if statement is not None]
    if len(statements) == 1:
        return statements[0]
    from sqlglot.errors import ParseError

    raise ParseError("Expected exactly one SQL statement.")
