"""The agent answers the three measure questions separately (Bug-10968).

Backing, time and derivation are independent properties of a measure; the
stored ``measure_type`` holds the derivation only.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.planning.measure_metadata import MeasureRoleMetadata
from src.prompt.assembler import _row_filterable_measure_names


def _row(name, *, measure_type="standard", uda=None, variant=None, agg="sum"):
    return SimpleNamespace(
        name=name, measure_type=measure_type, default_agg=agg,
        user_defined_attribute_id=uda,
        variant_kind=variant,
        variant_of_measure_id="m-base" if variant else None,
    )


def test_row_filterable_measures_are_plain_standard_sums_of_either_backing():
    rows = [
        _row("amount"),
        _row("net_amount", uda="uda-1"),
        _row("amount_prior_year", variant="prior_year"),
        _row("net_amount_ytd", uda="uda-1", variant="ytd"),
        _row("margin_pct", measure_type="calculated"),
        _row("group_revenue", measure_type="composite"),
        _row("avg_amount", agg="avg"),
        _row("hidden_amount"),
    ]
    visible = {row.name for row in rows} - {"hidden_amount"}
    assert _row_filterable_measure_names(rows, visible) == ["amount", "net_amount"]


@pytest.mark.parametrize(
    ("values", "notes", "effective"),
    [
        # A plain measure the modeller declared non-additive, either backing.
        ({"measure_type": "standard", "is_additive": False},
         ["standard_measure_declared_non_additive"], False),
        ({"measure_type": "standard", "is_additive": False,
          "user_defined_attribute_id": "uda-1"},
         ["standard_measure_declared_non_additive"], False),
        # A time variant is not "a standard measure" although its stored
        # measure_type is "standard".
        ({"measure_type": "standard", "is_additive": False, "variant_kind": "prior_year"},
         ["time_variant_treated_non_additive"], False),
        ({"measure_type": "calculated", "is_additive": False, "expression": "a/b"},
         ["calculated_measure_treated_non_additive"], False),
        # A composite measure is derived, never "a standard measure".
        ({"measure_type": "composite", "is_additive": False}, [], False),
        ({"measure_type": "composite", "is_additive": True}, [], False),
        ({"measure_type": "standard", "is_additive": True}, [], True),
    ],
)
def test_additivity_notes_name_the_property_that_applies(values, notes, effective):
    metadata = MeasureRoleMetadata.from_mapping("m", values)
    assert metadata.additivity_notes == notes
    assert metadata.effective_is_additive() is effective
