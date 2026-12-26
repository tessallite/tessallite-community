"""The three independent properties of a measure, and where each is stored.

A measure answers three separate questions. Each has one field that holds the
answer, and every reader asks through the predicates below.

* Backing: physical (reads a source column) or user-defined attribute.
  Held by ``user_defined_attribute_id`` (and ``source_column_id``).
* Time: standard or time variant. Held by ``variant_kind`` together with its
  base-measure reference ``variant_of_measure_id``.
* Derivation: plain, calculated (an expression over other measures) or
  composite (across models). Held by the stored ``measure_type``.

The stored token ``standard`` therefore means only "not calculated and not
composite". It says nothing about time variants or user-defined attributes.

``physical`` is not a declared ``measure_type``. Where it arrives from outside
(an import bundle, a seed, a stored row written before the rule) it states the
backing, so the measure is stored as plain and must really read a source
column; ``canonical_measure_type`` is the one rule for that boundary.

``measure_kinds_cases.json`` beside this module is the truth table. The
TypeScript mirror ``shared-ui/src/utils/measureKind.ts``, used by the web app
and the Excel add-in, runs the same table in
``frontend/src/utils/measureKind.test.ts``.
"""
from __future__ import annotations

from typing import Any, Mapping

DERIVATION_PLAIN = "standard"
DERIVATION_CALCULATED = "calculated"
DERIVATION_COMPOSITE = "composite"

#: The declared values of the stored ``measure_type``.
MEASURE_TYPES: frozenset[str] = frozenset(
    {DERIVATION_PLAIN, DERIVATION_CALCULATED, DERIVATION_COMPOSITE}
)

#: The calculation mode of a calculated measure that declares none.
CALCULATION_AS_WRITTEN = "expression_as_written"

ADDITIVE_AGGS: frozenset[str] = frozenset({"sum", "count"})

#: The aggregation of a measure that stores none.
DEFAULT_AGGREGATION = "sum"

#: An undeclared token that states the backing, accepted only on import.
PHYSICAL_BACKING_TOKEN = "physical"


class UndeclaredMeasureTypeError(ValueError):
    """A measure carries a ``measure_type`` the product cannot classify."""


def _field(measure: Any, name: str) -> Any:
    if isinstance(measure, Mapping):
        return measure.get(name)
    return getattr(measure, name, None)


def _token(measure: Any) -> str:
    return str(_field(measure, "measure_type") or "").strip().lower()


def is_calculated(measure: Any) -> bool:
    """Derivation: an expression over other measures."""
    return _token(measure) == DERIVATION_CALCULATED


def calculation_mode(measure: Any) -> str:
    """How a calculated measure is computed; an undeclared mode is as written."""
    return _field(measure, "calc_agg_mode") or CALCULATION_AS_WRITTEN


def is_completed_calculation(measure: Any) -> bool:
    """Calculated from already aggregated measures, so it has no value per row."""
    return is_calculated(measure) and calculation_mode(measure) == CALCULATION_AS_WRITTEN


def is_composite(measure: Any) -> bool:
    """Derivation: composed from measures of several models."""
    return _token(measure) == DERIVATION_COMPOSITE


def is_derived(measure: Any) -> bool:
    """Derivation: calculated or composite, that is, not plain."""
    return is_calculated(measure) or is_composite(measure)


def default_aggregation(measure: Any) -> str:
    """The aggregation a measure is read with when the query writes none.

    A caller that must refuse a measure without a stored aggregation reads the
    field itself. A measure calculated as written has one value per group, fixed
    by its formula: its ``default_agg`` says nothing, and only SUM, not a COUNT,
    returns that value when it is written around the measure (Bug-19739).
    """
    if is_completed_calculation(measure):
        return DEFAULT_AGGREGATION
    return str(_field(measure, "default_agg") or "").strip().lower() or DEFAULT_AGGREGATION


def is_uda_backed(measure: Any) -> bool:
    """Backing: the measure reads a user-defined attribute."""
    return _field(measure, "user_defined_attribute_id") is not None


def is_time_variant(measure: Any) -> bool:
    """Time: the measure is a time variant of a base measure."""
    return (
        _field(measure, "variant_kind") is not None
        or _field(measure, "variant_of_measure_id") is not None
    )


def _is_cross_model_reference(measure: Any) -> bool:
    """The measure takes its value from a measure of another model."""
    return (
        _field(measure, "cross_model_source_measure_id") is not None
        or _field(measure, "cross_model_source_model_id") is not None
    )


def is_semi_additive(measure: Any) -> bool:
    """Balance: the measure is totalled over time by its own period rule.

    Its stored sum adds the dates together, which is not the measure's value.
    """
    return bool(_field(measure, "semi_additive_behavior"))


def effective_is_additive(measure: Any) -> bool | None:
    """Whether displayed cells may be summed, or None when undeclared.

    The measure's definition takes precedence over its stored flag, including
    flags written before calculated, composite or period measures were checked.

    A cross-model reference is never summed. Its own ``default_agg`` does not
    describe the referenced measure, and the referenced model publishes on its
    own, so its aggregation can change without the referencing model being
    published again. A total of a reference comes from the query router, which
    computes the referenced measure at the total's grain, as for composites.
    """
    if not _additive_shape(measure) or _field(measure, "non_additive_declared") is True:
        return False
    declared = _field(measure, "is_additive")
    return None if declared is None else bool(declared)


def _additive_shape(measure: Any) -> bool:
    agg = str(_field(measure, "default_agg") or "").strip().lower()
    return not (
        (agg and agg not in ADDITIVE_AGGS)
        or is_semi_additive(measure)
        or is_time_variant(measure)
        or is_derived(measure)
        or _is_cross_model_reference(measure)
    )


def declares_non_additive(measure: Any) -> bool:
    """Recognize an explicit refusal to sum, including older eligible rows."""
    return _field(measure, "non_additive_declared") is True or (
        _field(measure, "is_additive") is False and _additive_shape(measure)
    )


def is_plain_physical_standard(measure: Any) -> bool:
    """Plain, not attribute-backed and not a time variant, all three at once."""
    return not (
        is_derived(measure) or is_uda_backed(measure) or is_time_variant(measure)
    )


def canonical_measure_type(
    row: Mapping[str, Any], *, accept_backing_token: bool
) -> str:
    """Return the declared ``measure_type`` for *row*, or refuse it.

    ``accept_backing_token`` is True on the import, seed, rehydrate and
    stored-data paths, where ``physical`` is read as a statement about the
    backing. The create and update API passes False and accepts only the
    declared tokens.
    """
    raw = row.get("measure_type")
    token = str(raw or "").strip().lower()
    if not token:
        return DERIVATION_PLAIN
    if token in MEASURE_TYPES:
        return token
    label = row.get("name") or row.get("id")
    declared = ", ".join(sorted(MEASURE_TYPES))
    if accept_backing_token and token == PHYSICAL_BACKING_TOKEN:
        if (
            row.get("source_column_id") is None
            or row.get("user_defined_attribute_id") is not None
            or row.get("expression")
        ):
            raise UndeclaredMeasureTypeError(
                f"Measure {label!r} has measure type 'physical', which says it "
                "reads a source column, but it has no source column of its own "
                "or is defined by a user-defined attribute or an expression. "
                f"Set its measure type to one of: {declared}."
            )
        return DERIVATION_PLAIN
    raise UndeclaredMeasureTypeError(
        f"Measure {label!r} has measure type {raw!r}, which is not a measure "
        f"type. Use one of: {declared}."
    )


def canonicalise_measure_rows(rows: Any) -> int:
    """Apply the import rule to a list of measure rows in place.

    Used for the measure rows of a model snapshot (an import bundle, a stored
    model version). Returns the number of rows whose token changed. Rows that
    are not mappings are left for the caller's own shape checks.
    """
    changed = 0
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or "measure_type" not in row:
            continue
        canonical = canonical_measure_type(row, accept_backing_token=True)
        if row["measure_type"] != canonical:
            row["measure_type"] = canonical
            changed += 1
    return changed


__all__ = [
    "ADDITIVE_AGGS",
    "CALCULATION_AS_WRITTEN",
    "DEFAULT_AGGREGATION",
    "DERIVATION_CALCULATED",
    "DERIVATION_COMPOSITE",
    "DERIVATION_PLAIN",
    "MEASURE_TYPES",
    "PHYSICAL_BACKING_TOKEN",
    "UndeclaredMeasureTypeError",
    "calculation_mode",
    "canonical_measure_type",
    "canonicalise_measure_rows",
    "default_aggregation",
    "effective_is_additive",
    "is_calculated",
    "is_completed_calculation",
    "is_composite",
    "is_derived",
    "is_plain_physical_standard",
    "is_semi_additive",
    "is_time_variant",
    "is_uda_backed",
]
