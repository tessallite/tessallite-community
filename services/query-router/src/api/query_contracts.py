"""Request, response and evidence types of the query-router API (Bug-10470: split out of ``routes``)."""
from __future__ import annotations

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    import collections.abc as _owner_collections_abc
    import src.ir.logical_query as _owner_ir_logical_query
    import typing as _owner_typing

from src.api.filter_contract import SemanticMeasureFilter

import dataclasses
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, get_args
from typing import Literal
from typing import Optional

from fastapi import HTTPException, status
from pydantic import AwareDatetime
from pydantic import BaseModel
from pydantic import Field
from pydantic import PrivateAttr
from pydantic import PlainSerializer
from pydantic import computed_field
from pydantic import field_validator, model_serializer, model_validator
from pydantic.json_schema import SkipJsonSchema
from pydantic_core import PydanticCustomError

from shared.result_members import ResultMembers
from shared.db.runtime import ExecutionReceiptDraft, receipt_content_hash
from shared.query_log_client_kinds import RequestClientKindLiteral
from shared.schemas.domains.dimensions_measures import OutputMeasureFormat
from shared.semantic.kpi_formatter import plain_number_text
from shared.security.execute_contract import (
    ROW_SECURITY_DENY_ALL_RULE_ID, answer_narrowed_by_row_security,
)
from src.api.field_surface_groups import FieldGrouping
from src.api.measure_values import encode_dimension_values
from src.ir.logical_query import BoundQuery
from src.ir.logical_query import LogicalQuery
from src.ir.logical_query import OutputMeasure
from src.ir.logical_query import RouteDecision
from src.params.named_object_namespace import InvalidNamedObjectNamespace
from src.security import CompiledPredicate, has_active_rules


DENY_ALL_RULE_ID = ROW_SECURITY_DENY_ALL_RULE_ID
DEPLOYED_SNAPSHOT_INVALID = "DEPLOYED_SNAPSHOT_INVALID"


class DeployedSnapshotConflict(HTTPException):
    """HTTP refusal for a deployed definition the router cannot serve."""

    def __init__(self, detail: str | Exception | None = None) -> None:
        if isinstance(detail, InvalidNamedObjectNamespace):
            # The conflict can involve names outside this caller's visible surface.
            detail = "The deployed named-object namespace is invalid. Repair and redeploy the model."
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": DEPLOYED_SNAPSHOT_INVALID,
                "detail": str(detail or "") or (
                    "The deployed model snapshot is missing, malformed, or uses an "
                    "unsupported format. Verify the installed version and redeploy the model."
                ),
            },
        )


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class ExpectedDeploymentBinding(BaseModel):
    """One deployment identity observed by an upstream preflight."""

    model_id: str
    deployed_version_id: str
    deploy_epoch: int = Field(ge=0)


class RequestedFreshnessSpec(BaseModel):
    """P4.1 request freshness: CURRENT (default), MAX_AGE, or only-provable AS_OF."""

    mode: Literal["CURRENT", "MAX_AGE", "AS_OF"] = "CURRENT"
    max_age_seconds: Optional[int] = Field(default=None, gt=0)
    as_of: Optional[datetime] = None


class HistoricalTableCommit(BaseModel):
    """The last commit of one source table at the moment a build is pinned to."""

    table: list[str] = Field(min_length=1, max_length=3)
    committed_at: AwareDatetime


class RequestedGroupContext(BaseModel):
    fact_group_id: Optional[str] = Field(default=None, min_length=1)
    model_fact_groups: Optional[dict[str, str]] = None

    def requested_group_for(self, model_id: str) -> str | None:
        choices: dict[str, str] = {}
        for key, value in (self.model_fact_groups or {}).items():
            normalized = key.strip().casefold()
            if not normalized or not value.strip():
                raise HTTPException(status_code=422, detail="Invalid model fact-group choice")
            if normalized in choices and choices[normalized] != value:
                raise HTTPException(status_code=422, detail="Conflicting model fact-group choices")
            choices[normalized] = value
        chosen = choices.get(str(model_id).strip().casefold())
        if str(model_id).casefold() == str(self.model_id).casefold():
            if self.fact_group_id is not None and chosen is not None and chosen != self.fact_group_id:
                raise HTTPException(status_code=422, detail="Conflicting home fact-group choices")
            return self.fact_group_id if self.fact_group_id is not None else chosen
        return chosen


class ExecuteRequest(RequestedGroupContext):
    @model_validator(mode="before")
    @classmethod
    def reject_explicit_program_selector(cls, value: Any) -> Any:
        if isinstance(value, dict) and "semantic_program_id" in value:
            raise ValueError("semantic_program_id is not a public query selector")
        if isinstance(value, dict) and "composed_fact_group_id" in value:
            raise ValueError("composed_fact_group_id is not a public query selector")
        if isinstance(value, dict) and value.get("protocol") == "dax":
            raise ValueError(
                "DAX is not accepted here; send DAX to the XMLA endpoint, or send SQL."
            )
        if isinstance(value, dict) and "resolved_parameters" in value:
            # Bug-10464: ``resolved_parameters`` is producer-side capture filled
            # by ``apply_parameters``; ``exclude=True`` hides it on output only.
            # A client value would be persisted in the receipt as parameter
            # evidence, so input is ignored.
            value = {k: v for k, v in value.items() if k != "resolved_parameters"}
        return value

    model_id: str
    raw_query: str
    expected_deployed_version_id: str | None = None
    # Label SQL traffic for QueryLog and metrics. All accepted SQL protocols
    # use the same syntax and grouping validation.
    protocol: Literal["jdbc", "mcp"] = "jdbc"
    # Input dialect the producer wrote the SQL in. The parser honours this
    # so identifier quoting matches the producer's flavour. Defaults to
    # postgres (the canonical internal dialect for this stack); BigQuery,
    # Spark, and other sqlglot dialect names are also accepted.
    dialect: Optional[str] = None

    @field_validator("dialect")
    @classmethod
    def validate_input_dialect(cls, value: str | None) -> str | None:
        from src.parsing.sql_parser import UnknownInputDialect, _normalize_dialect

        try:
            _normalize_dialect(value)
        except UnknownInputDialect as exc:
            raise PydanticCustomError(
                "unknown_input_dialect", "Unknown SQL input dialect {dialect}.",
                {"dialect": repr(value)},
            ) from exc
        return value

    # Bug-10330: /explain only — return the SQL in canonical PostgreSQL instead of
    # the source's dialect. Aggregate builds use it and translate the SQL once,
    # with sqlglot, when it is sent to a database. /execute ignores it.
    canonical_sql: bool = False
    # Service-only (/explain with pocket/NQ refresh scope): pin every physical
    # source read in the pre-render AST to this proven source-clock instant
    # before lowering once to the source dialect. /execute and public callers
    # ignore it.
    historical_read_as_of: SkipJsonSchema[Optional[datetime]] = Field(default=None)
    # Service-only, with the field above: a source that reads a table only at a
    # commit gets each table's last commit at that instant. A table missing here
    # leaves the build unpinned.
    historical_read_commits: SkipJsonSchema[Optional[list[HistoricalTableCommit]]] = Field(default=None)
    # An internal refresh may request hidden diagnostics. Consumer visibility
    # comes from the resolved persona, regardless of this request flag.
    include_hidden: bool = False
    # Per-query route override. "source" skips aggregate + pocket matching;
    # "aggregate" or "pocket" requires a match or raises NoAggregateMatchError.
    force_route: Optional[str] = None
    # Optional requested persona. The resolver validates the choice and
    # determines the caller's default when it is omitted.
    persona_id: Optional[str] = None
    # Bug-10452: the caller's chosen Persona per model, for composite operands
    # on OTHER models (``persona_id`` stays the home model's choice). Each entry
    # is validated by the ordinary resolver for its own model; a model with no
    # entry resolves exactly as before.
    model_personas: Optional[dict[str, str]] = None
    # Observability label forwarded by the gateway. This is not used for
    # authorization or routing decisions. Bug-6430: "drill" tags the internal
    # drill-through REST executor so its traffic is attributable in QueryLog
    # and metrics rather than blending into BI JDBC traffic.
    # Bug-8070: the accepted set is derived from the single canonical domain
    # (shared/query_log_client_kinds.py) rather than restated here — restating it
    # is what let the KPI bridge ship with no origin and made "headless"/"agent"/
    # "mcp" writable long before the log filter accepted them (Bug-7451).
    client_kind: Optional[Literal[RequestClientKindLiteral, "plugin"]] = None
    # F-027-02: hard cap on returned rows, applied after parse by
    # clamping the logical query's LIMIT (the smaller of the two wins).
    # Added for the MCP server's TESSALLITE_ROW_LIMIT feature; optional
    # and backwards-compatible for all other callers.
    row_limit: Optional[int] = Field(default=None, ge=1)
    # F-029-01: JDBC session variables captured by the gateway from
    # ``SET app.<name> = <value>`` statements, keyed ``app.<name>``. The
    # gateway forwards them on every execute (router_client.execute_query);
    # the query-router resolves them against the model's declared
    # parameters (persona default > session var > model default) and binds
    # the values into the SQL as type-safe literals before parsing. Absent
    # this field, Pydantic's ``extra="ignore"`` silently dropped them and
    # no parameterised query could ever resolve.
    session_vars: Optional[dict[str, str]] = None
    relation_aliases: dict[str, str] = Field(default_factory=dict)
    # The JDBC catalogue reports the model, persona and field visibility mode
    # for each referenced relation. It never grants a caller that scope.
    jdbc_relation_scopes: dict[str, tuple[str, str | None, bool]] | None = None
    # Bug-8285: member-caption projection signal. The XMLA gateway sets this to
    # the list of dimension names whose members may carry a friendly CAPTION
    # alongside their key. For each named dimension that resolves and is the key
    # of a hierarchy level declaring a display attribute (Bug-10627), the execute
    # handler augments the bound query to project ``<display_col> AS
    # "<dim>__caption"`` as a resolved companion column. The gateway's Execute
    # axis builder (mdx_execute._normalize_member_captions) reads that companion
    # column to render UName=key, Caption=display. Producer (gateway
    # router_client.execute_query) and consumer (this handler) MUST use the same
    # field name. None requests the default result transport. An empty list
    # requests typed member keys without additional display columns.
    caption_dimensions: Optional[list[str]] = None
    # Bug-9864: rollup-lattice grouping sets. The XMLA gateway plans one grain
    # query per rollup grain today; this field lets it ask for the whole lattice
    # in ONE source operation. Each entry is a list of SEMANTIC dimension names
    # that must be a subset of the bound query's GROUP BY grain; the source
    # rewriter renders ``GROUP BY GROUPING SETS ((...), ...)`` plus one
    # ``GROUPING(<expr>) AS "_grouping__<dim>"`` marker per grain column, which
    # the gateway reads to map each row back to its grain.
    #
    # Deliberately structured rather than expressed in the raw SQL: a client
    # ``GROUP BY GROUPING SETS`` is complex SQL and routes to passthrough, which
    # never binds semantic names to physical columns and is refused for every
    # persona-scoped caller. Carrying the lattice here keeps binding, the persona
    # gate, default filters, CLS and RLS byte-identical to the per-grain queries
    # this replaces, and layers the lattice on top of them at emission time.
    #
    # Always calculated from the source: an aggregate or pocket cannot serve a
    # lattice exactly for every aggregation (rolling a stored aggregate up is
    # exact for SUM/COUNT/MIN/MAX but NOT for COUNT_DISTINCT or AVG). The
    # caller needs no routing flag for that; ``force_route="source"`` is
    # accepted and changes nothing, any other ``force_route`` is refused.
    # Aggregate serving of lattices is a later enhancement. Producer (gateway
    # ``router_client.execute_query``) and consumer (this handler) MUST use the
    # same field name.
    grouping_sets: Optional[list[list[str]]] = None
    # Agent preflight binding. This is a narrowing assertion only: query-router
    # compares each entry with the deployed model identity it pins locally and
    # refuses any missing, extra, or changed model before child preparation.
    expected_deployments: Optional[dict[str, ExpectedDeploymentBinding]] = None
    # Internal producer-side capture populated by ``_bind_query_parameters``;
    # excluded from the HTTP contract and used only to preserve the typed
    # deployed parameter values in the runtime receipt.
    # P4.1: optional freshness mode for saved-result legality. Omitted = CURRENT.
    requested_freshness: Optional[RequestedFreshnessSpec] = None
    resolved_parameters: dict[str, Any] = Field(
        default_factory=dict, exclude=True, repr=False
    )


    # CR-002 Finding 1: ``user_identity`` is no longer accepted on the
    # request body. It was client-controlled and defaulted to an empty
    # string from the gateway, which poisoned every audit-log line.
    # Identity is now derived from the validated JWT claim
    # (``current_user.email``) at the route handler.


class TraceStep(BaseModel):
    """One stage of the query routing pipeline."""

    stage: str       # parser | binder | router | rewriter | executor
    title: str       # Short label rendered in the diagram
    detail: str      # Longer explanation rendered in the tooltip
    status: str      # ok | warn | error
    data: dict[str, Any] = {}


class TargetSystemInfo(BaseModel):
    name: Optional[str] = None
    type: Optional[str] = None       # postgresql | bigquery | hadoop_spark
    location: Optional[str] = None   # schema / dataset / database


class AggregateUsedInfo(BaseModel):
    id: str
    physical_table_name: str
    grain: list[str]
    creation_reason: Optional[str] = None
    status: Optional[str] = None


class PocketUsedInfo(BaseModel):
    id: str
    physical_table_name: str
    status: Optional[str] = None
    refresh_policy: Optional[str] = None


class PipelineTrace(BaseModel):
    steps: list[TraceStep] = []
    target_system: Optional[TargetSystemInfo] = None
    aggregate_used: Optional[AggregateUsedInfo] = None
    pocket_used: Optional[PocketUsedInfo] = None


class FieldCompatibilityIssueResponse(BaseModel):
    code: str
    severity: Literal["error", "warning"] = "error"
    measure_name: Optional[str] = None
    dimension_name: Optional[str] = None
    message: str
    compatible_dimension_names: list[str] = []


class FieldCompatibilityFeedback(BaseModel):
    status: Literal["compatible", "incompatible", "not_analyzed"]
    issues: list[FieldCompatibilityIssueResponse] = []


class ResultSourceInvalidation(BaseModel):
    """A source update and the last successful refresh of the same saved result."""

    invalidated_at: datetime
    last_refreshed_at: Optional[datetime] = None


class ResultFreshness(BaseModel):
    """Freshness of the rows actually served by an execute response."""

    last_refreshed_at: Optional[datetime] = None
    source_invalidated_at: Optional[datetime] = Field(default=None, exclude_if=lambda value: value is None)
    source_invalidations: list[ResultSourceInvalidation] = Field(default_factory=list, exclude_if=lambda value: not value)
    latest_refresh_failed: Optional[bool] = Field(default=None, exclude_if=lambda value: value is None)
    oldest_working_table_published_at: Optional[datetime] = Field(default=None, exclude_if=lambda value: value is None)
    is_live: bool
    is_stale: bool


@dataclasses.dataclass(frozen=True, slots=True)
class ComposedResultDimension:
    """A projected alignment key from a governed composed answer."""

    name: str
    display_name: str | None
    is_time_dim: bool
    id: str
    grain_rank: int


def _serialize_result_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Carry binary cells as hexadecimal and round decimals as their plain digits."""
    encoded = []
    for row in rows:
        text = {
            name: plain_number_text(value) if isinstance(value, Decimal) else bytes(value).hex()
            for name, value in row.items()
            if isinstance(value, (bytes, bytearray, memoryview, Decimal))
        }
        encoded.append(row | text if text else row)
    return encoded


WireResultRows = Annotated[
    list[dict[str, Any]], PlainSerializer(_serialize_result_rows, when_used="json"),
]


PartRouteType = Literal["source", "raw", "aggregate", "pocket", "named_query", "composite", "kpi_metadata", "unknown"]
_PART_ROUTE_TYPES = frozenset(get_args(PartRouteType))


class QueryPartRoute(BaseModel):
    route_type: PartRouteType
    last_refreshed_at: datetime | None = None
    # The part's own rows were re-served from the result cache.
    cache_status: Literal["cache_hit"] | None = Field(default=None, exclude_if=lambda value: value is None)


class RowSecurityNarrowingReport(BaseModel):
    """Answer details that say whether row security narrowed the rows (Phase 3 Q5).

    Derived from the subclass's ``security_rules_applied`` so the flag and the
    rule ids can never disagree; true for a deny-all as well.
    """

    @computed_field
    @property
    def narrowed_by_row_security(self) -> bool:
        return answer_narrowed_by_row_security(self)


class ExecuteResponse(RowSecurityNarrowingReport):
    _aggregate_skipped_reasons: list[str] = PrivateAttr(default_factory=list)
    _period_cells_route: str | None = PrivateAttr(default=None)
    _composed_dimensions: list[ComposedResultDimension] = PrivateAttr(default_factory=list)
    _jsonb_values_decoded: bool = PrivateAttr(default=False)
    _result_security_scope: str | None = PrivateAttr(default=None)

    rows: WireResultRows
    columns: list[str]
    # Scalar types for governed dimension projections, including bound period expressions.
    # JSON transports exact scalars as strings; preview consumers restore them
    # from this metadata rather than guessing from their display spelling.
    column_types: dict[str, str] = {}
    # Governed roles for output columns whose projection can be identified.
    # A missing key means the role is unknown.
    column_roles: dict[str, Literal["dimension", "measure"]] = Field(default_factory=dict)
    # Agent exports need to distinguish exact Decimal strings from text.
    # None means this response did not supply that information.
    decimal_columns: list[str] | None = None
    # Typed presentation identities for this exact row order, built before JSON.
    result_members: SkipJsonSchema[ResultMembers | None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    # The deployed model binding used by this execution. A consumer checking
    # a definition against returned rows must have both parts: a redeploy can
    # keep the version id while advancing the epoch.
    executed_deployed_version_id: Optional[str] = None
    executed_deploy_epoch: Optional[int] = None
    # Population selected by the governed bind, for dependent member reads.
    # Only internal agent replies include this envelope. Null inside means base access.
    executed_persona: dict[str, str | None] | None = Field(default=None, exclude_if=lambda value: value is None)
    executed_fact_group_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # Public display hints are keyed by actual result labels. Only an unchanged
    # projection can inherit a format from its bound measure.
    measure_formats: dict[str, OutputMeasureFormat] | None = Field(default=None, exclude_if=lambda value: value is None)

    # Internal Agent presentation metadata from the same bind as the rows.
    # None is unavailable. An empty mapping proves no unchanged measure outputs.
    output_measures: SkipJsonSchema[dict[str, OutputMeasure] | None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    # The actual source endpoint for a source execution, never an accelerator
    # or a best-effort receipt. Request-local clock consumers use this binding
    # to keep one reference date across expressions on the same source.
    # Released to authoring callers and the authenticated internal KPI hop.
    executed_source_id: Optional[str] = None
    # IDs from this execution's governed bind. None means this route cannot
    # prove result lineage for AI disclosure; consumers must fail closed.
    bound_field_ids: Optional[list[str]] = None
    # Physical columns from the pinned bind, paired with their model. AI tag
    # decisions use these identities against current tags, not editable fields.
    # Released to authoring callers and authenticated internal AI/KPI hops.
    bound_source_columns: Optional[list[dict[str, str]]] = None
    # MCP is an AI tool surface. Only a live lineage/tag verdict may release
    # result values to its model-visible response; absent means unproven.
    ai_disclosure: Literal["allowed", "withheld"] | None = None
    persona_defaults_applied: bool = Field(default=False, exclude_if=lambda value: not value)
    # This response's rows were re-served from the result cache.
    cache_status: Literal["cache_hit"] | None = None
    # A newly composed answer used at least one part re-served from the
    # result cache. The answer itself is not a cache hit.
    cached_parts: bool = Field(default=False, exclude_if=lambda value: not value)
    acceleration: Literal["hit", "partial", "miss"] | None = None
    route_type: str                  # pocket | aggregate | source | composite
    # Phase 5.2 — route selection reason, carried on every response so
    # the frontend badge can show why the router picked this path
    # without issuing a second /explain call.
    reason: str = ""
    aggregate_id: Optional[str]
    pocket_id: Optional[str] = None
    execution_ms: int
    bytes_processed: int
    rows_returned: int
    # Bug-7998 / F-027-02 [CRITICAL]: explicit completeness for callers that
    # supply a ``row_limit`` (the MCP server passes ``TESSALLITE_ROW_LIMIT``).
    # When a row_limit is applied we fetch cap+1 and trim, so ``truncated``
    # tells the caller that MORE rows matched than were returned — a capped
    # extract must never be presented as the whole result. ``row_limit`` is
    # the effective cap (None when the caller applied no row_limit).
    # Backwards-compatible defaults keep JDBC/XMLA/DAX consumers unaffected.
    truncated: bool = False
    row_limit: Optional[int] = None
    # Some time-comparison cells are empty because their counterpart period
    # could not be matched; ``reason`` carries the explanation for people.
    comparison_unavailable: SkipJsonSchema[bool] = Field(
        default=False, exclude_if=lambda value: not value,
    )
    # Physical SQL is retained internally and released by the HTTP response
    # boundary under the model's authoring entitlement.
    routed_sql: Optional[str] = None
    # Bug-8449 / Bug-8427: the active row-security rule ids the router applied to
    # THIS execution (empty when none fired). The same datum ``ExplainResponse``
    # has always carried, published on the execute path too because an executing
    # consumer needs it more than an explaining one: without it, a result set
    # emptied by a row-security predicate is indistinguishable from a genuinely
    # empty one, and a caller that renders the scalar (the KPI builder) shows a
    # governance denial as "No Data". Carries the ``__deny_all__`` sentinel when
    # the F-007-01 fail-closed coverage gate denied every row, so a consumer can
    # branch structurally instead of regex-matching the prose ``reason``.
    # Rule IDS ONLY — never predicate SQL or rule names, so the field discloses
    # that a policy applied, never what it filters on.
    security_rules_applied: list[str] = []
    row_security_simulation: SkipJsonSchema[dict[str, Any] | None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    _row_security_binding: dict[str, Any] | None = PrivateAttr(default=None)
    # Bug-9894 / persona-layering rule 4 (audit row A26): why the pre-aggregated
    # ``$KPIs`` artifact (``kpi_latest``) could not serve THIS caller, or None
    # when it did. ``kpi_latest`` holds one value per KPI computed over ALL
    # rows, so it may only serve a persona whose own narrowing the artifact
    # demonstrably carries. When it cannot, the handler serves NO artifact row
    # and names the channel here -- ``rls_live`` (an active row-security rule
    # without an authorised bypass) or ``default_filters_live`` (the persona
    # carries mandatory default filters) -- so the caller recomputes the
    # scorecard live on the persona path rather than reading an empty rowset as
    # "this model has no KPIs". A reason ID, never predicate text: it discloses
    # that a policy applied, never what it filters on. Only the ``$KPIs``
    # handler ever sets it.
    kpi_artifact_skip_reason: Optional[str] = None
    # Bug-8365 / Bug-8103: result-level freshness, derived from the artifact
    # that THIS route actually served. Source/raw routes are live. Accelerated
    # routes carry the persisted materialisation timestamp and current stale /
    # overdue verdict. None means the artifact metadata could not be proven;
    # consumers must not invent an "as of" time in that case.
    freshness: Optional[ResultFreshness] = None
    part_routes: list[QueryPartRoute] | None = Field(default=None, exclude_if=lambda value: value is None)
    trace: PipelineTrace = PipelineTrace()
    field_compatibility: Optional[FieldCompatibilityFeedback] = None
    # Phase 2: durable runtime evidence for this acknowledgement.  The ID is
    # a locator only; retrieval still requires the caller's tenant/project/
    # model authorization.
    receipt_id: Optional[str] = None
    # A side-by-side total has an independent governed receipt for each part.
    part_receipt_ids: Optional[list[str]] = None
    # Safe, immutable origin metadata copied into a later cache-hit receipt.
    # This is deliberately separate from the UI trace: trace steps are
    # diagnostics, not durable receipt/step/source evidence.
    receipt_origin: Optional[dict[str, Any]] = None
    # Bug-10652: ``{key dimension column: caption companion column}`` for every
    # caption the router projected (``ExecuteRequest.caption_dimensions``). The
    # gateway reads which result columns are captions from this map, never from
    # a ``__caption`` name suffix (a measure may legitimately be named so).
    caption_columns: Optional[dict[str, str]] = None

    @model_serializer(mode="wrap", when_used="json")
    def _serialize_execute(self, serialize):
        """Keep declared member keys exact across the JSON boundary; measures stay JSON numbers."""
        payload = serialize(self)
        if "rows" in payload:
            payload["rows"] = encode_dimension_values(payload["rows"], [
                name for name in self.column_types if self.column_roles.get(name) != "measure"
            ])
        return payload


@dataclasses.dataclass(frozen=True, slots=True)
class DeferredExecutionEvidence:
    """Governed child result held for a caller-owned parent acknowledgement.

    This is an in-process handoff between the query-router execution seam and
    a composing caller. It contains ordinary bound/route/source evidence and
    typed result values, but it never publishes a receipt or success telemetry.
    """

    bound: BoundQuery
    decision: RouteDecision
    rows: tuple[dict[str, Any], ...]
    columns: tuple[str, ...]
    chosen_source: Any
    bytes_processed: int
    elapsed_ms: int
    persona: Any | None
    # An internal log; None when it could not be built. Never read to decide scope.
    receipt_draft: ExecutionReceiptDraft | None
    # Bug-10041: set when a PUBLISHED workarea was selected before source
    # execute; rows may be empty and staging must attach this generation.
    reused_generation: Any | None = None
    # The tenant the governed execution ran for; the composing caller checks it.
    tenant_id: str | None = None
    freshness: ResultFreshness | None = None
    # The successful artifact refresh proved by the cold read or the warm key.
    reuse_artifact_refreshed_at: datetime | None = None


@dataclasses.dataclass(slots=True)
class GovernedQueryPreparation:
    """The shared bind/security preparation owned by the query-router."""

    logical_query: LogicalQuery
    bound: BoundQuery
    persona: Any | None
    field_compatibility: FieldCompatibilityFeedback | None
    compiled_rls: CompiledPredicate | None
    rls_policy_hash: str
    persona_defaults_applied: bool = False

    @property
    def unrestricted_population(self) -> bool:
        return not (
            getattr(self.persona, "default_filters", None)
            or (
                not getattr(self.persona, "bypass_row_security", False)
                and has_active_rules(self.compiled_rls)
            )
        )


class FieldTargetAvailability(BaseModel):
    kind: Literal["table", "column", "user_defined_attribute", "measure", "dimension", "hierarchy", "hierarchy_level"]
    id: str
    table_id: str | None = None
    status: Literal["available", "partial", "unavailable", "unknown"]
    reason: str | None = None


class FieldSurface(BaseModel):
    """Stable identities that survived a governed star bind."""

    measures: list[str]
    dimensions: list[str]
    hierarchies: list[str]
    hidden_measures: list[str] = Field(default_factory=list)
    hidden_dimensions: list[str] = Field(default_factory=list)
    # Explicit WHERE identities, not a projection/discovery catalogue.
    filter_dimensions: list[str] = Field(default_factory=list)
    measure_names: list[str] = Field(default_factory=list)
    dimension_names: list[str] = Field(default_factory=list)
    hierarchy_names: list[str] = Field(default_factory=list)
    # Backing attribute metadata admitted through standalone fields.
    # A hierarchy level's binding publishes its logical result only.
    columns: list[str] = Field(default_factory=list)
    user_defined_attributes: list[str] = Field(default_factory=list)
    model_id: str | None = None
    deployed_version_id: str | None = None
    persona_id: str | None = None
    fact_group_id: str | None = None
    targets: list[FieldTargetAvailability] = Field(default_factory=list)
    grouping: FieldGrouping | None = None
    # Only headless metadata can turn these governed join proofs into a response.
    _join_ids: set[str] = PrivateAttr(default_factory=set)
    _catalogue_hidden_measures: list[str] = PrivateAttr(default_factory=list)



class JdbcCatalogueField(BaseModel):
    id: str
    name: str
    display_name: str | None = None
    description: str | None = None
    display_folder: str | None = None
    data_type: str | None = None
    default_agg: str | None = None
    is_star_column: bool = True
    is_nullable: bool = True
    is_primary_key: bool = False


class JdbcCatalogueFields(BaseModel):
    dimensions: list[JdbcCatalogueField]
    measures: list[JdbcCatalogueField]


class CatalogueFieldSurface(FieldSurface):
    cacheable_with_model_revision: bool = False
    catalogue_hidden_measures: list[str] = Field(default_factory=list)
    measure_expressions: dict[str, str] = Field(default_factory=dict)
    glossary_descriptions: dict[str, dict[str, str]] = Field(default_factory=dict)
    # Selector dependencies for home-bound composite definitions.
    composite_operand_models: dict[str, list[str]] = Field(default_factory=dict)
    jdbc_fields: JdbcCatalogueFields | None = None
    # Whether the caller may receive physical lineage (calendar tables and
    # columns, derived-field SQL) for this surface. False unless requested.
    physical_metadata_disclosed: bool = False


class JoinKeyField(BaseModel):
    """Logical metadata for one explicitly bound join-key projection."""

    name: str
    kind: Literal["dimension", "measure"]
    id: str | None = None
    data_type: str | None = None
    display_name: str | None = None
    is_time_dim: bool | None = None
    default_agg: str | None = None
    format: str | None = None
    semi_additive_behavior: str | None = None


class ExplainResponse(BaseModel):
    route_type: str
    aggregate_id: Optional[str]
    pocket_id: Optional[str] = None
    reason: str
    # Physical SQL is released under the model's authoring entitlement.
    rewritten_query: Optional[str] = None
    requested_measures: list[str]
    requested_dimensions: list[str]
    grain: list[str]
    query_fingerprint: str
    # F-005-06: the active row-security rule ids the router applied to this
    # rewrite (empty when none fired). Surfaced from the route decision so
    # internal callers that must NOT cache a row-filtered result — pocket
    # refresh materialisation — can fail closed structurally instead of
    # string-matching the rewrite. Backwards-compatible default for all other
    # consumers.
    security_rules_applied: list[str] = []
    # Service-only compile evidence has no place in public Explain replies.
    materialization_key_checks: SkipJsonSchema[list[dict[str, str]] | None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    materialization_source_schema: SkipJsonSchema[dict[str, Any] | None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    pocket_function_semantics_version: SkipJsonSchema[int | None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    function_semantics_version: SkipJsonSchema[int | None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    named_query_population_contract_version: SkipJsonSchema[int | None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    historical_read_applied: SkipJsonSchema[bool | None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    historical_read_tables: SkipJsonSchema[list[list[str]] | None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    pocket_population: Optional[dict[str, Any]] = None
    pocket_output_source_columns: Optional[list[dict[str, str]]] = None
    trace: PipelineTrace = PipelineTrace()
    field_compatibility: Optional[FieldCompatibilityFeedback] = None
    # F-004-05 / F-004-06: skip-token honesty for explain consumers. JDBC NOTICE
    # for route_type is a CP-02 consumer of these fields.
    aggregate_skipped_reasons: list[str] = []
    filter_columns_missing: list[str] = []
    field_surface: Optional[FieldSurface] = None
    composition_steps: list[dict[str, Any]] = Field(default_factory=list)
    _join_key_field: JoinKeyField | None = PrivateAttr(default=None)
    _named_query_star_projection: tuple[str, ...] = PrivateAttr(default=())
    _named_query_preparation: GovernedQueryPreparation | None = PrivateAttr(default=None)


class BatchExplainRequest(RequestedGroupContext):
    model_id: str
    persona_id: Optional[str] = None
    expected_deployed_version_id: str | None = None
    model_personas: Optional[dict[str, str]] = None
    statements: list[str] = Field(min_length=1)
    measure_filters: list[SemanticMeasureFilter] = Field(default_factory=list)
    require_verdicts: bool = False
    include_join_key_fields: bool = False
    saved_item: bool = False
    client_kind: Optional[RequestClientKindLiteral] = None



class BatchExplainResponse(BaseModel):
    verdicts: list[bool]
    join_key_fields: list[JoinKeyField | None] | None = None
    saved_item: Literal[True] | None = None


class DeployedParameterInfo(BaseModel):
    """A parameter a SQL query may reference as ``@name``."""

    name: str                       # display form WITHOUT the leading '@'
    # Bug-9493: exact persisted/deployed name (may retain a leading '@').
    # Distinct from ``name`` so ``@Region`` and legacy ``Region`` do not collapse.
    canonical_name: str
    param_type: str                 # string | number | date | date_range | multi_value
    display_name: Optional[str] = None
    description: Optional[str] = None
    default_value: Any = None
    allowed_values: Any = None
    # False when the parameter has no default: the caller MUST supply a value
    # (session var or persona filter) or the query is refused.
    has_default: bool = False
    # The exact JDBC session-variable key that overrides it. Published rather
    # than left for the client to assemble, because the gateway lower-cases the
    # key and a client that built ``app.<AuthoredCase>`` would never match.
    session_var_key: str
    # R2-PCR-002: picker gate — colliding sigil/bare rows are not SQL-addressable
    # as distinct overrides, so they must not render as usable inputs.
    sql_usable: bool = True
    unusable_reason: Optional[str] = None


class DeployedNamedSetInfo(BaseModel):
    """A named set/list, with whether a SQL query can expand it."""

    name: str
    list_type: str
    sql_usable: bool
    member_count: int | None = None  # Calculated members are evaluated at execution.
    data_type: Optional[str] = None
    unusable_reason: Optional[str] = None


class DeployedNamedQueryOutputColumn(BaseModel):
    """One derived output column of a deployed Named Query.

    Mirrors ``shared.schemas.domains.governance_advanced.NamedQueryOutputColumn``
    field-for-field — the producer stores ``{"name", "type"}`` dicts, so a
    consumer that flattened them to strings would publish
    ``"{'name': 'branch_id', 'type': 'string'}"`` as a column name.
    """

    name: str
    type: Optional[str] = None


class DeployedNamedQueryInfo(BaseModel):
    """A Named Query a SQL query may reference as ``SELECT * FROM @name``."""

    id: str
    name: str
    shape: str
    sql_usable: bool
    description: str | None = None
    display_folder: str | None = None
    output_columns: list[DeployedNamedQueryOutputColumn] = []
    artifact_column_types: dict[str, str] = Field(default_factory=dict)
    artifact_generation: Optional[str] = None
    unusable_reason: Optional[str] = None


class DeployedNamedObjectsResponse(BaseModel):
    """Everything a SQL client needs to offer and validate ``@name`` tokens."""

    model_id: str
    deployed_version_id: Optional[str] = None
    parameters: list[DeployedParameterInfo] = []
    named_sets: list[DeployedNamedSetInfo] = []
    named_queries: list[DeployedNamedQueryInfo] = []
    # Internal JDBC allocator input: deployed name to Named Query id.
    withdrawn_named_queries: SkipJsonSchema[dict[str, str] | None] = Field(
        default=None, exclude_if=lambda value: value is None,
    )


class ValidateResponse(BaseModel):
    """Validate-only response. `ok=False` means a friendly error message
    was captured and the caller should display it; HTTP status stays 200."""

    ok: bool
    error_type: Optional[Literal[
        "deployed_snapshot_unavailable", "rls_cross_source_mapping", "pocket_creator_access_revoked",
        "composed_query_unsupported",
        "query_planning_failed", "query_parameter_invalid", "invalid_between_bounds",
    ]] = None
    errors: list[str] = []
    warnings: list[str] = []
    requested_measures: list[str] = []
    requested_dimensions: list[str] = []
    # Types already resolved by binding, keyed by the selected output name.
    # Maintenance consumers must not resolve logical aliases a second time.
    dimension_types: dict[str, str] = Field(default_factory=dict)
    query_fingerprint: Optional[str] = None
    filters: Optional[list[dict[str, Any]]] = None
    grain: list[str] = []
    has_unresolvable_where: bool = False
    has_complex_sql: bool = False
    limit: Optional[int] = None
    # Bug-11749: the parsed OFFSET and SELECT DISTINCT, so a pocket writer can
    # refuse a definition whose cached rows would not be the full subset.
    offset: Optional[int] = None
    has_distinct: bool = False
    select_star: bool = False
    from_tables: list[str] = []
    field_compatibility: Optional[FieldCompatibilityFeedback] = None



class DiscoverMembersRequest(RequestedGroupContext):
    model_id: str
    dimension_name: str
    persona_id: Optional[str] = None
    model_personas: Optional[dict[str, str]] = None
    # A caller can request a smaller page. Discovery caps the returned page
    # at the member and source row limits and may read one spare member.
    limit: Optional[int] = Field(default=None, ge=1)
    # Text a member must contain, matched literally inside the governed member
    # query before the limit, so a page can reach members past the first one.
    search: Optional[str] = Field(default=None, max_length=255)
    # Opt-in complete sequence for XMLA navigation, with normal Execute context.
    execution_context: bool = False
    expected_deployed_version_id: str | None = Field(
        default=None, description="Expected deployment for an execution-context member read.",
    )
    session_vars: Optional[dict[str, str]] = None


class DiscoverMembersResponse(BaseModel):
    members: list[dict[str, Any]]
    levels: list[str]
    # Bug-8453 / R4 finding 3: member discovery runs through route_query with
    # the caller's principal, so RLS applies. Without this field a deny-all
    # returns zero members and every member picker in the product (the
    # named-set builder, the Excel CUBEMEMBER wizard, the Report Builder)
    # renders "this dimension has no members" -- the same false statement
    # Bug-8453 removed from the /execute surfaces, on a route the original
    # enumeration never covered because both guards were route-shaped.
    # Rule IDS only, never predicate SQL.
    security_rules_applied: list[str] = []
    # True when the member list leaves out part of the governed domain, even
    # when it satisfies the requested prefix.
    truncated: bool = False
    # Ordinary discovery reports whether it returned the whole domain.
    # Execution-context and shared-field discovery also accept a proven
    # requested prefix as complete.
    complete: Optional[bool] = None
    executed_deployed_version_id: Optional[str] = None
    executed_deploy_epoch: Optional[int] = None



class QueryRewriteRow(BaseModel):
    """One distinct (raw, rewritten) pair seen by the router."""

    model_id: Optional[str] = None
    query_fingerprint: str
    raw_query: str
    rewritten_query: Optional[str] = None
    route_type: str
    hit_count: int
    last_seen: str
    first_seen: str


class QueryRewritesResponse(BaseModel):
    rows: list[QueryRewriteRow]


def _composed_query_unsupported_detail(exc: Exception) -> dict[str, str]:
    return {"message": str(exc), "error_type": "composed_query_unsupported"}


def _result_too_large_detail(exc: Exception) -> dict[str, str]:
    """The typed 413 body for a result over the row or byte cap."""
    return {"message": str(exc), "error_type": "result_too_large"}

def _security_rule_ids(decision: _owner_ir_logical_query.RouteDecision) -> list[str]:
    """Rule ids applied by *decision*, in the shape both API responses publish.

    Single helper so the execute and explain paths cannot drift: a consumer that
    branches on ``__deny_all__`` from one endpoint must see the identical value
    from the other.

    Reads the attribute defensively, matching the precedent already set by
    ``logging.query_logger`` — several internal callers build a duck-typed
    decision, and a DIAGNOSTIC field must never be able to break the execution
    path it merely describes.
    """
    return [
        str(r.get("rule_id"))
        for r in (getattr(decision, "security_rules_applied", None) or [])
        if isinstance(r, dict) and r.get("rule_id")
    ]

def _deployment_identity(model: _owner_typing.Any) -> dict[str, _owner_typing.Any]:
    """The deployed version and deploy epoch an answer was read from.

    A consumer comparing answers (a grouped read) needs both: a redeploy can
    keep the version id while advancing the epoch.
    """
    version_id = getattr(model, "deployed_version_id", None)
    return {
        "executed_deployed_version_id": str(version_id) if version_id is not None else None,
        "executed_deploy_epoch": getattr(model, "deploy_epoch", None),
    }

def row_security_binding(compiled: CompiledPredicate | None) -> dict[str, Any]:
    """Describe the policy carried by the route that served a probe."""
    return {
        "compiled_predicate": compiled.sql_expression if compiled is not None else None,
        "applied_rules": list(compiled.applied_rules) if compiled is not None else [],
    }


def _result_security_scope(
    *, model: Any, persona: Any, compiled: CompiledPredicate | None,
    fact_group_id: str | None = None,
) -> str | None:
    """Fingerprint governed result evidence for the structured answer adapter."""
    from src.receipts import retained_result_scope_fingerprint

    scope = retained_result_scope_fingerprint(
        model=model, persona=persona, compiled=compiled, fact_group_id=fact_group_id,
    )
    if scope is None:
        return None
    return receipt_content_hash({
        "population": scope,
        "persona_id": str(persona.id) if persona is not None else None,
        "includes_hidden_columns": bool(getattr(persona, "includes_hidden_columns", False)),
        "policy_hash": compiled.policy_hash if has_active_rules(compiled) else None,
    })


def _composite_part_evidence(parts: _owner_collections_abc.Sequence[ExecuteResponse]) -> dict[str, _owner_typing.Any]:
    """Deployment identity and freshness of an answer built from governed parts.

    Every part must have read the same deployed model (constitution 4.7); a
    redeploy between parts refuses the answer, as a grouped read does. The
    answer is live only when every part is live, stale when any part is
    stale, and as old as its oldest refreshed part; freshness that one part
    cannot prove is not claimed for the whole. A part re-served from the
    result cache keeps its own freshness record but was not read for this
    request, so it cannot make the whole answer live; it is not stale for
    that reason alone.
    """
    import fastapi as _owner_fastapi
    identities = {(part.executed_deployed_version_id, part.executed_deploy_epoch) for part in parts}
    if len(identities) != 1:
        raise _owner_fastapi.HTTPException(
            status_code=_owner_fastapi.status.HTTP_409_CONFLICT,
            detail={"message": "The model deployment changed while the answer was being read. "
                               "Refresh and try again.", "error_type": "deployment_changed"},
        )
    version_id, epoch = next(iter(identities))
    groups = {part.executed_fact_group_id for part in parts}
    return {
        "executed_deployed_version_id": version_id,
        "executed_deploy_epoch": epoch,
        "executed_fact_group_id": next(iter(groups)) if len(groups) == 1 else None,
        "persona_defaults_applied": any(part.persona_defaults_applied for part in parts),
        "freshness": combine_result_freshness([_served_freshness(part) for part in parts]),
        "cached_parts": any(part.cache_status == "cache_hit" or part.cached_parts for part in parts),
        "part_routes": [
            QueryPartRoute(
                route_type=part.route_type if part.route_type in _PART_ROUTE_TYPES else "unknown",
                last_refreshed_at=part.freshness.last_refreshed_at if part.freshness is not None else None,
                cache_status=part.cache_status,
            )
            for part in parts
        ],
    }


def _served_freshness(part: ExecuteResponse) -> ResultFreshness | None:
    if part.cache_status == "cache_hit" and part.freshness is not None and part.freshness.is_live:
        return part.freshness.model_copy(update={"is_live": False})
    return part.freshness


def combine_result_freshness(parts: _owner_collections_abc.Sequence[ResultFreshness | None]) -> ResultFreshness | None:
    """Combine only known freshness and keep refresh times with their own updates."""
    known = [part for part in parts if part is not None]
    invalidations = {}
    for part in known:
        pairs = part.source_invalidations
        if not pairs and part.source_invalidated_at is not None:
            pairs = [ResultSourceInvalidation(
                invalidated_at=part.source_invalidated_at, last_refreshed_at=part.last_refreshed_at,
            )]
        for pair in pairs:
            invalidations[(pair.invalidated_at, pair.last_refreshed_at)] = pair
    updates = sorted(invalidations.values(), key=lambda item: item.invalidated_at, reverse=True)
    is_live = len(known) == len(parts) and all(part.is_live for part in known)
    is_stale = any(part.is_stale for part in known)
    failures = [part.latest_refresh_failed for part in known if part.latest_refresh_failed is not None]
    latest_refresh_failed = any(failures) if failures else None
    oldest_publication = min(
        (part.oldest_working_table_published_at for part in known
         if part.oldest_working_table_published_at is not None),
        default=None,
    )
    if updates:
        return ResultFreshness(
            last_refreshed_at=updates[0].last_refreshed_at,
            source_invalidated_at=updates[0].invalidated_at,
            source_invalidations=updates,
            latest_refresh_failed=latest_refresh_failed,
            oldest_working_table_published_at=oldest_publication,
            is_live=is_live, is_stale=is_stale,
        )
    if not parts or len(known) != len(parts):
        return None
    refreshed = [part.last_refreshed_at for part in known if part.last_refreshed_at is not None]
    return ResultFreshness(
        last_refreshed_at=min(refreshed, default=None),
        oldest_working_table_published_at=oldest_publication,
        latest_refresh_failed=latest_refresh_failed, is_live=is_live, is_stale=is_stale,
    )
