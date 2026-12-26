"""Auto-split from pydantic_models.py — Dimension, Measure"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from pydantic import AfterValidator, BaseModel, Field, PrivateAttr, computed_field, field_validator, model_validator

from shared.semantic.aggregate_build_messages import display_aggregate_build_message

from ..measure_formats import (
    CANONICAL_TIME_VARIANTS as _CANONICAL_TIME_VARIANTS,
    HIERARCHY_TIME_CALCS as _HIERARCHY_TIME_CALCS,
    HIERARCHY_TIME_UNITS as _HIERARCHY_TIME_UNITS,
    MEASURE_FORMAT_ERROR,
    MeasureFormatSection,
    TIME_VARIANT_ALIASES as _TIME_VARIANT_ALIASES,
    TIME_VARIANT_NAMES as _TIME_VARIANT_NAMES,
    TIME_VARIANTS_ACCEPTING_N as _TIME_VARIANTS_ACCEPTING_N,
    TIME_VARIANTS_REQUIRING_N as _VARIANTS_REQUIRING_N,
    custom_measure_format_sections,
    is_valid_format,
    measure_worksheet_format,
)

from ...aggregate_quantiles import QUANTILE_STAT_TYPES as _QUANTILE_STAT_TYPES
from ..measure_kinds import (
    ADDITIVE_AGGS,
    MEASURE_TYPES,
    effective_is_additive,
    canonical_measure_type as _canonical_measure_type,
    is_calculated as _is_calculated,
    is_composite as _is_composite,
    is_derived as _is_derived,
    is_time_variant as _is_time_variant,
)

from ._base import OrmBase

FIELD_NAME_MAX_LENGTH = 255


def derived_semi_additive_error(measure: Any, behavior: str | None) -> str | None:
    if behavior is None:
        return None
    if _is_calculated(measure):
        return "Calculated measures cannot use semi-additive behaviour."
    if _is_composite(measure):
        return "Composite measures cannot use semi-additive behaviour."
    return None


# Canonical valid semi_additive_behavior values. Single source of truth shared
# by the Measure validator below and the snapshot rehydrator's enum gate
# (F-020-09) so importers cannot store invalid enums bypassing the API layer.
#
# Wave 2 scope enforcement (#10): ``by_account`` was REMOVED from this set. It is
# not a supported product behaviour — per-account aggregation dispatch was never
# implemented, and the query rewriter already fails loud on it
# (``query-router/rewrite/source_sql.py`` / ``rewrite/calendar_support.py``).
# Removing it from the single source of truth means the forward create/update API
# rejects new by_account measures, and the rehydrate/import boundary
# (``rehydrator._validate_measure_enums``) imports any already-persisted
# by_account measure as a DISABLED measure (is_invalid + reason), the same
# mechanism used for any other unresolvable semi-additive token.
VALID_SEMI_ADDITIVE_BEHAVIORS: frozenset[str] = frozenset({
    "last_non_empty", "first_non_empty", "avg_of_children",
    "min", "max",
})

# Canonical valid default_agg values (Bug-6223). The additive/base set that the
# aggregate builder (grain_resolver.AGG_TEMPLATES) and query-time renderer
# (source_sql._wrap_agg) understand, plus the quantile stat suffixes
# (p01..p99) used by median/percentile measures.
#
# F-015-19: this set is a SUPERSET of what the frontend Measures panel offers.
# The panel's ``AGG_OPTIONS`` exposes only the six base aggregates
# (sum/avg/min/max/count/count_distinct); the quantile suffixes are accepted by
# the API and understood by materialisation but are NOT authorable in the
# drawer today (see G-015-02 / Bug-5891 for the median-routing decision). Do not
# assume UI parity from this comment.
#
# VALIDATION CONTRACT (two boundaries, deliberately asymmetric):
#   * FORWARD (strict, per-model-and-per-field): the ``_validate_default_agg``
#     validator runs strictly on ``MeasureCreate`` and tolerantly on
#     ``MeasureUpdate``. Create rejects legacy synonyms so fresh data stays
#     canonical; update canonicalizes only known historical synonyms
#     (average->avg, median->p50) so round-trip edits of old persisted rows do
#     not 422. A raw-API caller still cannot persist a free-form
#     aggregate (e.g. "total") that saves cleanly then fails-late at the source
#     with "TOTAL(...) does not exist" on either path. The semi-additive
#     validator (``_check_semi_additive_fields``) is wired on BOTH
#     ``MeasureCreate`` and ``MeasureUpdate`` (Bug-6620). Create rejects
#     non-canonical values strictly; Update validates when the field is supplied
#     (partial-update semantics: None = not supplied = no-op). The rehydrator
#     read-coercion below is the backstop that keeps such a persisted value from
#     bricking a later revert/import.
#   * READ / REHYDRATE (tolerant, read-coercion): the snapshot rehydrator
#     inserts measure rows directly, bypassing these validators, so it CANNOT be
#     strict — legacy saved versions and exported bundles carry pre-normalisation
#     tokens that a hard reject would brick (un-revertable / un-importable). Both
#     default_agg AND semi_additive_behavior are therefore read-coerced at
#     ``model_snapshot/rehydrator.py::_validate_measure_enums``: a known legacy
#     token maps to its canonical form (default_agg average->avg, median->p50;
#     semi_additive last_value->last_non_empty, ...); an unresolvable token
#     imports as a DISABLED measure (safe default + is_invalid + reason), never a
#     crash. Ecosystem mappers (atscale/dbt/cube) normalise on their own import
#     path so fresh imports already arrive canonical.
VALID_DEFAULT_AGGS: frozenset[str] = frozenset(
    {"sum", "avg", "min", "max", "count", "count_distinct"}
) | frozenset(_QUANTILE_STAT_TYPES)

LEGACY_DEFAULT_AGG_SYNONYMS: dict[str, str] = {
    "average": "avg",
    "median": "p50",
}

NON_ADDITIVE_AGGS: frozenset[str] = VALID_DEFAULT_AGGS - ADDITIVE_AGGS


def derive_is_additive(
    *,
    default_agg: Optional[str],
    measure_type: Optional[str] = "standard",
    variant_kind: Optional[str] = None,
    semi_additive_behavior: Optional[str] = None,
    cross_model_source_model_id: Any = None,
    cross_model_source_measure_id: Any = None,
    declared: Optional[bool] = None,
) -> bool:
    """Apply the measure additivity rule with the authoring default of True."""
    return effective_is_additive({
        "default_agg": default_agg,
        "measure_type": measure_type,
        "variant_kind": variant_kind,
        "semi_additive_behavior": semi_additive_behavior,
        "cross_model_source_model_id": cross_model_source_model_id,
        "cross_model_source_measure_id": cross_model_source_measure_id,
        "is_additive": declared,
    }) is not False


def _validate_default_agg(
    value: Optional[str],
    *,
    allow_legacy_synonyms: bool = False,
) -> Optional[str]:
    """Reject unknown aggregate functions at the schema boundary.

    Case-insensitive (query-time ``_wrap_agg`` upper-cases before use) and
    canonicalizes to lowercase so the persisted value matches the
    ``{name}__{default_agg}`` physical-column convention used by the
    aggregate/variant column builders. ``None`` (MeasureUpdate no-op) passes
    through unchanged. ``MeasureUpdate`` enables the legacy-synonym bridge so
    safe old rows can be edited and saved back as canonical values.
    """
    if value is None:
        return None
    canonical = value.strip().lower()
    if allow_legacy_synonyms:
        canonical = LEGACY_DEFAULT_AGG_SYNONYMS.get(canonical, canonical)
    if canonical not in VALID_DEFAULT_AGGS:
        raise ValueError(
            f"default_agg must be one of {sorted(VALID_DEFAULT_AGGS)}; "
            f"got {value!r}"
        )
    return canonical


# ---------------------------------------------------------------------------
# Dimension
# ---------------------------------------------------------------------------


class DimensionCreate(BaseModel):
    name: str = Field(max_length=FIELD_NAME_MAX_LENGTH)
    display_name: Optional[str] = None
    description: Optional[str] = None
    display_folder: Optional[str] = None
    source_table_id: Optional[uuid.UUID] = Field(default=None, description="ModelTable the column belongs to")
    source_column_name: Optional[str] = Field(default=None, description="Column name to resolve to source_column_id")
    data_type: Optional[str] = Field(default=None, description="Column data type; used to populate ModelColumn metadata")
    user_defined_attribute_id: Optional[uuid.UUID] = Field(default=None, description="User-defined attribute id")
    is_time_dim: bool = False
    time_grain: Optional[str] = None
    calc_expression: Optional[str] = Field(
        default=None,
        description="Direct expressions are unsupported; use a validated user_defined_attribute_id instead",
    )

    @model_validator(mode="after")
    def _check_calc_dimension_fields(self):
        has_source = self.source_table_id is not None or self.source_column_name is not None
        has_uda = self.user_defined_attribute_id is not None
        has_calc = self.calc_expression is not None
        if has_calc and (has_source or has_uda):
            raise ValueError(
                "calc_expression is mutually exclusive with source_column/source_table and user_defined_attribute"
            )
        return self


class DimensionUpdate(BaseModel):
    name: Optional[str] = None
    display_name: Optional[str] = None
    description: Optional[str] = None
    display_folder: Optional[str] = None
    source_table_id: Optional[uuid.UUID] = None
    source_column_name: Optional[str] = None
    # Bug-10442: accepted only so a request that sets it is refused (422) by the
    # update handler instead of being silently ignored. Remap with
    # source_table_id + source_column_name.
    source_column_id: Optional[uuid.UUID] = None
    user_defined_attribute_id: Optional[uuid.UUID] = None
    is_time_dim: Optional[bool] = None
    time_grain: Optional[str] = None
    calc_expression: Optional[str] = Field(
        default=None,
        description="Direct expressions are unsupported; null clears a stored expression",
    )


class ModelAlertResponse(OrmBase):
    """Serialised ``ModelAlert`` row consumed by the Model Health tab."""

    id: uuid.UUID
    model_id: uuid.UUID
    severity: str
    category: str
    title: str
    detail: Annotated[Optional[str], AfterValidator(display_aggregate_build_message)] = None
    related_object_type: Optional[str] = None
    related_object_id: Optional[uuid.UUID] = None
    first_seen_at: datetime
    last_seen_at: datetime
    occurrence_count: int
    resolved_at: Optional[datetime] = None
    dismissed_at: Optional[datetime] = None
    dismissed_by: Optional[uuid.UUID] = None


class DefaultDateFinding(BaseModel):
    """A measure whose default date dimension is missing or no longer valid."""

    measure_id: uuid.UUID
    measure_name: str
    reason: str


class ModelRevalidationReportResponse(BaseModel):
    """Summary counts returned by the manual revalidate endpoint.

    The two aggregate counts are information only: how many aggregates are
    disabled because they no longer fit the model, and how many returned to
    service in this pass. An aggregate only accelerates, so neither is part
    of the model's validity.
    """

    invalid_dimension_count: int
    invalid_measure_count: int
    invalid_aggregate_count: int
    invalid_fact_group_count: int = 0
    # Shared calculations of the model that are not composite measures and
    # cannot be computed (an invalid composite measure is counted as a measure).
    invalid_shared_calculation_count: int = 0
    newly_valid_dimension_count: int
    newly_valid_measure_count: int
    newly_valid_aggregate_count: int
    unresolved_hierarchy_issue_count: int = 0
    failed_pocket_count: int = 0
    unacknowledged_schema_drift_count: int = 0
    latest_recorded_schema_drift_at: Optional[datetime] = None
    # True when every selected table was checked against its current source binding.
    live_source_checked: bool = False
    # Selected tables with and without a current source answer.
    source_tables_checked: int = 0
    source_tables_not_checked: int = 0
    measure_warnings: list[MeasureWarningResponse] = []
    default_date_findings: list[DefaultDateFinding] = []


class RedundantPartnerInfo(BaseModel):
    """Hint that a semantic attribute is redundant to add to an aggregate.

    Surfaced on DimensionResponse / MeasureResponse so the aggregate
    picker UI can dim the entry and show a tooltip pointing at the
    fact-side canonical column. The API POST /aggregates endpoint also
    inspects this to reject redundant grains unless the caller passes
    ``confirm_redundant_grain=true``.
    """

    partner_column_name: str
    partner_table_name: str
    partner_physical_table: str
    join_type: str
    reason: str


class DimensionResponse(OrmBase):
    id: uuid.UUID
    model_id: uuid.UUID
    name: str
    display_name: Optional[str]
    description: Optional[str] = None
    effective_description: Optional[str] = None  # glossary > description, used by gateway
    display_folder: Optional[str] = None
    is_hidden: bool = False
    source_column_id: Optional[uuid.UUID] = None
    source_column_name: Optional[str] = None
    data_type: Optional[str] = None
    source_table_id: Optional[uuid.UUID] = None
    source_table_alias: Optional[str] = None
    source_table_display_name: Optional[str] = None
    user_defined_attribute_id: Optional[uuid.UUID] = None
    user_defined_attribute_name: Optional[str] = None
    is_time_dim: bool
    time_grain: Optional[str]
    calc_expression: Optional[str] = None
    calc_expression_tables: Optional[list] = None
    is_invalid: bool = False
    invalid_reason: Optional[str] = None
    redundant_partner: Optional[RedundantPartnerInfo] = None
    is_backed_attribute: Optional[bool] = None
    is_calculated_attribute: Optional[bool] = None
    high_cardinality: Optional[bool] = None
    # A field shared by fact groups: queried by name, but not one of the
    # model's own dimensions, so it has no source column or definition here.
    is_shared: bool = False
    warnings: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Measure
# ---------------------------------------------------------------------------

CALCULATED_AGG_MODES: frozenset[str] = frozenset(
    {"expression_as_written", "per_row_then_aggregate"}
)


def calc_agg_mode_error(measure_type: Optional[str], calc_agg_mode: Any) -> str | None:
    """The one rule for a measure's ``calc_agg_mode``, on every save path.

    A calculated measure states its mode: the two modes give different totals,
    so no path may leave it to a reader's default. Other measures have none.
    """
    if not _is_calculated({"measure_type": measure_type}):
        if calc_agg_mode is not None:
            return "calc_agg_mode is only valid when measure_type='calculated'"
        return None
    if calc_agg_mode is None:
        return f"calculated measures require calc_agg_mode ({sorted(CALCULATED_AGG_MODES)})"
    if not isinstance(calc_agg_mode, str) or calc_agg_mode not in CALCULATED_AGG_MODES:
        return (
            f"calc_agg_mode must be one of {sorted(CALCULATED_AGG_MODES)}; "
            f"got {calc_agg_mode!r}"
        )
    return None


def _reject_two_default_dates(column_id, uda_id) -> None:
    """A measure's default date dimension has one backing, not two."""
    if column_id is not None and uda_id is not None:
        raise ValueError(
            "Set date_dimension_column_id or date_dimension_uda_id, not both: "
            "a measure has one default date dimension."
        )


def _validate_variant_fields(
    variant_kind: Optional[str],
    variant_of_measure_id: Optional[uuid.UUID],
    variant_n: Optional[int],
) -> Optional[str]:
    """Cross-field check: variant_kind and variant_of must be paired; variant_n
    is only meaningful for parametric variants.

    Returns the (possibly canonicalized) variant_kind so alias kinds are
    folded to their canonical counterpart at the API boundary.

    Canonicalization is applied on create only — MeasureUpdate has no
    variant_kind field, so variant_kind is effectively immutable after
    creation (treat as create-time).
    """
    if (variant_kind is None) != (variant_of_measure_id is None):
        raise ValueError(
            "variant_kind and variant_of_measure_id must both be set or both be null"
        )
    if variant_kind is not None:
        # Fold known aliases to their canonical kind (e.g.
        # "period_to_date" -> "ytd").
        canonical = _TIME_VARIANT_ALIASES.get(variant_kind, variant_kind)
        # Accept any kind in TIME_VARIANT_NAMES (the permissive validation
        # surface).  This intentionally includes the undocumented extras
        # (lead, cagr, pct_change) so that pre-existing measures and
        # raw-API callers carrying those kinds continue to validate.
        # See measure_formats.py:210-217 for the design contract.
        if canonical not in _TIME_VARIANT_NAMES:
            raise ValueError(
                f"variant_kind {variant_kind!r} is not a supported time-variant; "
                f"accepted: {sorted(_TIME_VARIANT_NAMES)}"
            )
        variant_kind = canonical
    if variant_n is not None and variant_kind not in _TIME_VARIANTS_ACCEPTING_N:
        raise ValueError(
            "variant_n is only valid for parametric variants (trailing_n, moving_avg_n, cagr)"
        )
    # Bug-7181: variant_n must be explicitly supplied for parametric
    # variants. The previous behaviour silently defaulted to 12 or 30,
    # which assumes monthly grain. By requiring the caller to supply
    # variant_n, the modeller chooses a window size appropriate for the
    # data's actual grain.
    if variant_kind in _VARIANTS_REQUIRING_N and variant_n is None:
        raise ValueError(
            f"variant_n is required for {variant_kind} variants. "
            "Specify the number of periods for the rolling window "
            "(e.g. variant_n=12 for a 12-period trailing window)."
        )
    # Bug-7181: enforce a sensible range on variant_n.
    if variant_n is not None:
        if variant_n < 1:
            raise ValueError(
                f"variant_n must be >= 1; got {variant_n}"
            )
        if variant_n > 1000:
            raise ValueError(
                f"variant_n must be <= 1000 (got {variant_n}); "
                "extremely large window frames can cause performance "
                "issues on some database engines."
            )
    return variant_kind


def cross_model_measure_error(
    source_model_id: object,
    source_measure_id: object,
    *,
    has_local_definition: bool,
) -> str | None:
    """A remote measure has one complete reference and no competing source."""
    if (source_model_id is None) != (source_measure_id is None):
        return (
            "Cross-model measure is half-configured: cross_model_source_model_id "
            "and cross_model_source_measure_id must both be set or both be null"
        )
    if source_model_id is not None and has_local_definition:
        return "A cross-model measure cannot also have a local source or derivation."
    return None


def measure_source_conflict(measure: Any) -> str | None:
    """Validate competing definition sources on API, ORM and snapshot rows."""
    def get(field: str) -> Any:
        return measure.get(field) if isinstance(measure, dict) else getattr(measure, field, None)

    has_column = any(get(field) is not None for field in (
        "source_column_id", "source_table_id", "source_column_name",
    ))
    has_attribute = get("user_defined_attribute_id") is not None
    has_variant = any(get(field) is not None for field in ("variant_kind", "variant_of_measure_id"))
    has_program = any(get(field) is not None for field in ("composite_program", "semantic_program_id"))
    has_expression = get("expression") is not None or get("calc_agg_mode") is not None
    if has_column and has_attribute:
        return "Provide either a source column or a user-defined attribute."
    if reason := cross_model_measure_error(
        get("cross_model_source_model_id"), get("cross_model_source_measure_id"),
        has_local_definition=(
            has_column or has_attribute or has_variant or has_program or has_expression
            or _is_calculated(measure) or _is_composite(measure)
        ),
    ):
        return reason
    if _is_composite(measure) and (has_column or has_attribute or has_expression or has_variant):
        return "Composite measures take only composite_program: no source column, attribute, expression or variant."
    if not _is_composite(measure) and has_program:
        return "composite_program is only valid when measure_type='composite'"
    if _is_calculated(measure):
        if has_column or has_attribute:
            return "Calculated measures cannot have a source column or user-defined attribute."
        if has_variant:
            return "variants on calculated measures are not supported in v1"
    elif has_expression:
        return "expression and calc_agg_mode are only valid when measure_type='calculated'"
    return None


def required_measure_definition_error(measure: Any, *, stored: bool = False) -> str | None:
    """Require the definition of a derived measure in its input representation."""
    def get(field: str) -> Any:
        return measure.get(field) if isinstance(measure, dict) else getattr(measure, field, None)

    if _is_calculated(measure):
        expression = get("expression")
        if not isinstance(expression, str) or not expression.strip():
            return "calculated measures require a non-empty expression"
    if _is_composite(measure):
        if stored:
            try:
                uuid.UUID(str(get("semantic_program_id")))
            except ValueError:
                return "composite measures require a semantic_program_id with a valid UUID"
        elif not isinstance(get("composite_program"), dict):
            return "composite measures require composite_program"
    return None


def measure_backing_required_error(measure: Any) -> str | None:
    def get(field: str) -> Any:
        return measure.get(field) if isinstance(measure, dict) else getattr(measure, field, None)

    if (
        not _is_derived(measure) and not _is_time_variant(measure)
        and all(get(field) is None for field in (
            "source_column_id", "user_defined_attribute_id", "cross_model_source_model_id",
        ))
    ):
        return "Measure has no source mapping (no source column or attribute)"
    return None


def normalize_measure_name(name: str | None) -> str:
    name = name.strip() if name is not None else ""
    if not name or len(name) > 255 or any(char in name for char in "\"'\x00"):
        raise ValueError("A measure name must contain 1 to 255 characters and cannot contain quotes or a null character.")
    return name


def _validate_measure_format(value: str | None) -> str | None:
    if not is_valid_format(value):
        raise ValueError(MEASURE_FORMAT_ERROR)
    return value


MeasureFormat = Annotated[str | None, AfterValidator(_validate_measure_format)]


class MeasureCreate(BaseModel):
    name: str = Field(max_length=FIELD_NAME_MAX_LENGTH)
    display_name: Optional[str] = None
    description: Optional[str] = None
    display_folder: Optional[str] = None
    is_hidden: bool = False
    source_table_id: Optional[uuid.UUID] = Field(default=None, description="ModelTable the column belongs to")
    source_column_name: Optional[str] = Field(default=None, description="Column name to resolve to source_column_id")
    user_defined_attribute_id: Optional[uuid.UUID] = Field(default=None, description="User-defined attribute id")
    measure_type: str = "standard"
    expression: Optional[str] = None
    calc_agg_mode: Optional[str] = Field(
        default=None,
        description=(
            "Aggregation semantics for calculated measures: "
            "'expression_as_written' (combine pre-aggregated measures) or "
            "'per_row_then_aggregate' (evaluate at fact grain, then aggregate). "
            "Required when measure_type='calculated'; null otherwise."
        ),
    )
    data_type: str = "numeric"
    default_agg: str = "sum"
    format: MeasureFormat = Field(default=None, description="Preset format token or custom numeric pattern.")
    variant_kind: Optional[str] = Field(
        default=None,
        description="Time-variant kind; one of TIME_VARIANT_NAMES. Set together with variant_of_measure_id.",
    )
    variant_of_measure_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Base measure this variant derives from. Required when variant_kind is set.",
    )
    variant_n: Optional[int] = Field(
        default=None,
        description=(
            "Number of periods for trailing_n / moving_avg_n (required); "
            "number of reference-year members for cagr (omitted means 1)."
        ),
    )
    is_additive: bool = True
    _non_additive_declared: bool = PrivateAttr(default=False)
    semi_additive_behavior: Optional[str] = Field(
        default=None,
        description="Semi-additive aggregation across time: last_non_empty, first_non_empty, avg_of_children, min, max",
    )
    semi_additive_account_column_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "Retained for pre-existing data only. It was the per-account "
            "aggregation column used by the now-unsupported 'by_account' "
            "behaviour (#10); no supported behaviour reads it."
        ),
    )
    calendar_model_table_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "ModelTable (calendar alias) used by the time-variant resolver. "
            "Required at the API layer when the measure has any time-variant "
            "enabled. The linked ModelTable must have calendar_table_id set."
        ),
    )
    hierarchy_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Hierarchy used by period-boundary variants to resolve the calendar.",
    )
    date_dimension_column_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "Default date dimension, when it is backed by a physical date or "
            "timestamp column. The date a semi-additive behaviour orders by and "
            "totals per, and the ORDER BY anchor of window variants."
        ),
    )
    date_dimension_uda_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "Default date dimension, when it is backed by a user-defined "
            "attribute of type date. Set this or date_dimension_column_id, "
            "never both."
        ),
    )
    cross_model_source_model_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "UUID of a model in the same project that provides the source measure. "
            "Must be set together with cross_model_source_measure_id or both must be null."
        ),
    )
    cross_model_source_measure_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "UUID of the measure in the cross-model source model. "
            "Must be set together with cross_model_source_model_id or both must be null."
        ),
    )

    @field_validator("default_agg")
    @classmethod
    def _check_default_agg(cls, value: str) -> str:
        return _validate_default_agg(value)

    @model_validator(mode="after")
    def _check_one_default_date(self):
        _reject_two_default_dates(self.date_dimension_column_id, self.date_dimension_uda_id)
        return self

    @model_validator(mode="after")
    def _check_semi_additive_fields(self):
        # #10: ``by_account`` is no longer in VALID_SEMI_ADDITIVE_BEHAVIORS, so a
        # by_account authoring attempt is rejected here as an invalid enum. No
        # account-column requirement branch is needed any more (it was only
        # reachable for by_account, which never reaches this point).
        valid_behaviors = VALID_SEMI_ADDITIVE_BEHAVIORS
        if self.semi_additive_behavior is not None:
            if self.semi_additive_behavior not in valid_behaviors:
                raise ValueError(
                    f"semi_additive_behavior must be one of {sorted(valid_behaviors)}; "
                    f"got {self.semi_additive_behavior!r}"
                )
        return self

    @model_validator(mode="after")
    def _check_variant_fields(self):
        self.variant_kind = _validate_variant_fields(
            self.variant_kind,
            self.variant_of_measure_id,
            self.variant_n,
        )
        return self

    @model_validator(mode="after")
    def _check_measure_type_fields(self):
        # The declared derivation tokens only; see shared/schemas/measure_kinds.py.
        self.measure_type = _canonical_measure_type(
            {"name": self.name, "measure_type": self.measure_type},
            accept_backing_token=False,
        )
        if reason := derived_semi_additive_error(self, self.semi_additive_behavior):
            raise ValueError(reason)
        if reason := measure_source_conflict(self):
            raise ValueError(reason)
        if reason := required_measure_definition_error(self):
            raise ValueError(reason)
        if reason := calc_agg_mode_error(self.measure_type, self.calc_agg_mode):
            raise ValueError(reason)
        return self

    composite_program: Optional[dict[str, Any]] = Field(
        default=None,
        description=(
            "Required when measure_type='composite': {operands: [{id, model_id, "
            "measure_id, fact_group_id?}], combine: <numeric expression over "
            "{ref: {operand_id, measure_id}}>}. Lane 4."
        ),
    )

    @model_validator(mode="after")
    def _coerce_is_additive(self) -> "MeasureCreate":
        """Bug-8257: never persist ``is_additive=True`` on a measure whose own
        shape proves it cannot be summed.

        Coercion rather than rejection: ``is_additive`` defaults to True in the
        schema AND in the Measures panel's toggle, so a modeller picking ``avg``
        would otherwise get a 422 for a default they never chose. The response
        carries the coerced value, so the UI shows what was actually stored.

        A variant's ``default_agg`` is inherited from its base at persistence
        time and is not visible here, but ``variant_kind`` alone already forces
        False, so the variant leg needs no lookup.
        """
        self.is_additive = derive_is_additive(
            default_agg=self.default_agg,
            measure_type=self.measure_type,
            variant_kind=self.variant_kind,
            semi_additive_behavior=self.semi_additive_behavior,
            cross_model_source_model_id=self.cross_model_source_model_id,
            cross_model_source_measure_id=self.cross_model_source_measure_id,
            declared=not self.non_additive_declared,
        )
        return self

    def model_post_init(self, __context: Any) -> None:
        self._non_additive_declared = self.is_additive is False

    @property
    def non_additive_declared(self) -> bool:
        return self._non_additive_declared

    @field_validator("name", mode="before")
    @classmethod
    def _trim_name(cls, value: Any) -> Any:
        return normalize_measure_name(value) if isinstance(value, str) or value is None else value


class MeasureUpdate(BaseModel):
    name: Optional[str] = None
    display_name: Optional[str] = None
    description: Optional[str] = None
    display_folder: Optional[str] = None
    is_hidden: Optional[bool] = None
    source_table_id: Optional[uuid.UUID] = None
    source_column_name: Optional[str] = None
    user_defined_attribute_id: Optional[uuid.UUID] = None
    measure_type: Optional[str] = None
    expression: Optional[str] = None
    calc_agg_mode: Optional[str] = None
    data_type: Optional[str] = None
    default_agg: Optional[str] = None
    format: MeasureFormat = None
    variant_n: Optional[int] = None
    is_additive: Optional[bool] = None
    semi_additive_behavior: Optional[str] = None
    semi_additive_account_column_id: Optional[uuid.UUID] = None
    calendar_model_table_id: Optional[uuid.UUID] = None
    hierarchy_id: Optional[uuid.UUID] = None
    date_dimension_column_id: Optional[uuid.UUID] = None
    date_dimension_uda_id: Optional[uuid.UUID] = None
    cross_model_source_model_id: Optional[uuid.UUID] = None
    cross_model_source_measure_id: Optional[uuid.UUID] = None
    composite_program: Optional[dict[str, Any]] = None

    @model_validator(mode="after")
    def _check_one_default_date(self):
        _reject_two_default_dates(self.date_dimension_column_id, self.date_dimension_uda_id)
        return self

    @field_validator("name")
    @classmethod
    def _trim_name(cls, value: str | None) -> str:
        return normalize_measure_name(value)

    @field_validator("measure_type")
    @classmethod
    def _check_measure_type_token(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return _canonical_measure_type(
            {"measure_type": value}, accept_backing_token=False,
        )

    @field_validator("default_agg")
    @classmethod
    def _check_default_agg(cls, value: Optional[str]) -> Optional[str]:
        return _validate_default_agg(value, allow_legacy_synonyms=True)

    @model_validator(mode="after")
    def _check_semi_additive_fields(self):
        """Bug-6620: validate semi_additive_behavior on update, not just create.

        A PATCH previously bypassed the canonical-enum gate, allowing free-form
        values like ``last_value`` to persist and fail late (at query time or
        aggregate build). The validator mirrors MeasureCreate but is tolerant of
        None (partial update: field not supplied -> no-op).
        """
        # #10: ``by_account`` is no longer valid, so a PATCH that sets it is
        # rejected here as an invalid enum — a persisted by_account measure
        # cannot be edited to stay by_account, and no supported behaviour needs
        # the account column, so no account-column branch remains.
        if self.semi_additive_behavior is not None:
            valid_behaviors = VALID_SEMI_ADDITIVE_BEHAVIORS
            if self.semi_additive_behavior not in valid_behaviors:
                raise ValueError(
                    f"semi_additive_behavior must be one of {sorted(valid_behaviors)}; "
                    f"got {self.semi_additive_behavior!r}"
                )
        return self

    @model_validator(mode="after")
    def _check_variant_n_range(self) -> "MeasureUpdate":
        """Bug-7181 (codex F3): validate variant_n range on PATCH too.

        MeasureCreate requires variant_n for parametric variants and
        rejects out-of-range values. MeasureUpdate applies the same range
        check; the route distinguishes omission from an explicit null using
        the stored kind, so a required window size cannot be cleared.
        """
        if self.variant_n is not None:
            if self.variant_n < 1:
                raise ValueError(
                    f"variant_n must be >= 1; got {self.variant_n}"
                )
            if self.variant_n > 1000:
                raise ValueError(
                    f"variant_n must be <= 1000 (got {self.variant_n}); "
                    "extremely large window frames can cause performance "
                    "issues on some database engines."
                )
        return self

    @model_validator(mode="after")
    def _check_cross_model_ref_update(self) -> "MeasureUpdate":
        if reason := cross_model_measure_error(
            self.cross_model_source_model_id, self.cross_model_source_measure_id,
            has_local_definition=False,
        ):
            raise ValueError(reason)
        return self


class MeasureFormatPresentation(BaseModel):
    sections: list[MeasureFormatSection]
    excel_pattern: str


def measure_format_presentation(fmt: str | None) -> MeasureFormatPresentation | None:
    """How to show a custom format; None for no format or a preset token."""
    if sections := custom_measure_format_sections(fmt):
        return MeasureFormatPresentation(
            sections=sections, excel_pattern=measure_worksheet_format(sections),
        )
    return None


class OutputMeasureFormat(BaseModel):
    """Display format of one query output column."""

    format: str
    format_presentation: MeasureFormatPresentation | None = None


class MeasureResponse(OrmBase):
    id: uuid.UUID
    model_id: uuid.UUID
    name: str
    display_name: Optional[str]
    description: Optional[str] = None
    effective_description: Optional[str] = None  # glossary > description, used by gateway
    display_folder: Optional[str] = None
    is_hidden: bool = False
    declared_is_hidden: Optional[bool] = None
    source_is_hidden: Optional[bool] = None
    source_column_id: Optional[uuid.UUID] = None
    source_column_name: Optional[str] = None
    source_column_data_type: Optional[str] = None
    source_table_id: Optional[uuid.UUID] = None
    user_defined_attribute_id: Optional[uuid.UUID] = None
    user_defined_attribute_name: Optional[str] = None
    measure_type: str
    expression: Optional[str] = None
    referenced_measure_names: list[str] = Field(default_factory=list)
    calc_agg_mode: Optional[str] = None
    data_type: str
    default_agg: str
    format: Optional[str] = None
    display_currency: Optional[str] = None  # populated on published measure reads
    variant_kind: Optional[str] = Field(
        default=None,
        description="Time-variant kind on this row; null for plain/UDA measures.",
    )
    variant_of_measure_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Base measure this variant derives from; null for plain/UDA measures.",
    )
    period_date_dimension_ids: Optional[list[uuid.UUID]] = None
    period_date_known: Optional[bool] = None
    variant_n: Optional[int] = Field(
        default=None,
        description="Resolved N for parametric variants (trailing_n, moving_avg_n).",
    )
    calendar_model_table_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Calendar alias used by the time-variant resolver; null on plain measures with no variants.",
    )
    hierarchy_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Hierarchy used by period-boundary variants to resolve the calendar.",
    )
    resolved_calendar_id: Optional[uuid.UUID] = None
    resolved_date_col_id: Optional[uuid.UUID] = None
    date_dimension_column_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Default date dimension when backed by a physical column.",
    )
    date_dimension_uda_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Default date dimension when backed by a user-defined attribute.",
    )
    is_additive: bool
    non_additive_declared: Optional[bool] = None
    semi_additive_behavior: Optional[str] = None
    semi_additive_account_column_id: Optional[uuid.UUID] = None
    is_invalid: bool = False
    invalid_reason: Optional[str] = None
    cross_model_source_model_id: Optional[uuid.UUID] = None
    cross_model_source_measure_id: Optional[uuid.UUID] = None
    composite_program: Optional[dict[str, Any]] = None
    redundant_partner: Optional[RedundantPartnerInfo] = None
    eligible_variant_kinds: Optional[list[str]] = Field(
        default=None,
        description=(
            "Variant kinds the frontend may offer as ticks on this base measure — "
            "intersection of the associated hierarchy's level capabilities with the "
            "source-level calendar binding. Populated only for non-variant base "
            "measures; null for variant rows and measures without a time hierarchy."
        ),
    )
    created_at: datetime
    updated_at: datetime

    @computed_field
    @property
    def format_presentation(self) -> MeasureFormatPresentation | None:
        return measure_format_presentation(self.format)

    @model_validator(mode="after")
    def _publish_effective_additivity(self) -> "MeasureResponse":
        self.is_additive = effective_is_additive(self) is not False
        return self


class CalculatedExpressionValidateRequest(BaseModel):
    default_agg: str = "sum"

    @field_validator("default_agg")
    @classmethod
    def _check_default_agg(cls, value: str) -> str:
        return _validate_default_agg(value)

    expression: str = Field(description="The calculated-measure DSL expression to validate.")
    self_measure_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "When validating an edit to an existing calculated measure, pass its id "
            "so the cycle detector excludes the row's current expression."
        ),
    )
    calc_agg_mode: Optional[str] = Field(
        default=None,
        description="The proposed aggregation mode, used for a sample value.",
    )
    measure_name: Optional[str] = Field(
        default=None, description="The proposed measure name, used for a sample value.",
    )
    sample: bool = Field(
        default=False,
        description="Also read one bounded sample value from the model's source.",
    )


class CalculatedExpressionValidateResponse(BaseModel):
    valid: bool
    referenced_measure_ids: list[uuid.UUID] = Field(default_factory=list)
    referenced_measure_names: list[str] = Field(default_factory=list)
    error: Optional[str] = Field(
        default=None,
        description="Populated when valid=false with a human-readable reason.",
    )
    sample_value: Optional[str] = Field(
        default=None, description="One bounded sample value from the source, when requested and available.",
    )
    sample_error: Optional[str] = Field(
        default=None, description="Why a requested sample value could not be computed.",
    )


class CompositeMeasureValidateRequest(BaseModel):
    composite_program: dict[str, Any] = Field(description="The proposed composite measure program.")
    measure_name: Optional[str] = None
    sample: bool = Field(
        default=False,
        description="Also read one bounded sample value for the composite from its operands' sources.",
    )


class CompositeMeasureValidateResponse(BaseModel):
    valid: bool
    error: Optional[str] = None
    sample_value: Optional[str] = None
    sample_error: Optional[str] = None


class MeasureRenameImpactItem(BaseModel):
    """One consumer a measure rename would touch (Bug-9394)."""
    consumer_type: str = Field(
        description=(
            "One of: measure | kpi | saved_query | scratchpad_measure | "
            "cross_model_recipe | model_alias_map | named_set | named_query | "
            "quantile_coverage. This is the CLOSED vocabulary the rename plan "
            "emits on either list; the producer draws every value from "
            "measure_rename.RENAME_CONSUMER_TYPES. 'named_set' and 'named_query' "
            "appear only in 'blockers' when their definitions depend on the "
            "measure, and 'quantile_coverage' only in 'rewrites' (the "
            "coverage row is invalidated, with field '$invalidated')."
        ),
    )
    consumer_id: str
    consumer_name: Optional[str] = None
    field: str = Field(
        description=(
            "The field that would be rewritten (e.g. 'expression', "
            "'target_expression', 'business_definition'), or '$invalidated' "
            "for a consumer that is dropped rather than rewritten."
        ),
    )


class MeasureRenameImpactResponse(BaseModel):
    """What renaming a measure would do, computed without changing anything.

    Bug-9394: the KPI DSL binds measures by NAME. The rename cascade rewrites
    every KPI expression that binds the old name, but the modeller had no way to
    see WHICH KPIs would change before committing. This is the preview behind
    the confirmation dialog: ``rewrites`` is what the rename fixes up
    automatically, ``blockers`` is what it cannot safely rewrite — each blocker
    makes the PATCH fail with 409 and the same reference list.
    """
    measure_id: uuid.UUID
    current_name: str
    new_name: str
    safe: bool = Field(
        description=(
            "True when the rename has NO UNREWRITABLE REFERENCES — i.e. "
            "'blockers' is empty, so the cascade would not 409 on this check. "
            "It is NOT a prediction that the PATCH will succeed: this preview "
            "does not check name uniqueness, and a "
            "concurrent edit can add a blocker between the preview and the "
            "PATCH. A safe=true rename can still be rejected for those reasons."
        ),
    )
    rewrites: list[MeasureRenameImpactItem] = Field(default_factory=list)
    blockers: list[MeasureRenameImpactItem] = Field(default_factory=list)
