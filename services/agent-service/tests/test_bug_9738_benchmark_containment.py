"""Bug-9738 containment is deleted; the judge owns those wrong-number cases."""
from __future__ import annotations

import src.planning.validation as validation
from src.planning.shape import normalize_result_shape


def test_benchmark_containment_and_average_fact_are_gone():
    assert not hasattr(validation, "detect_benchmark_containment")
    assert not hasattr(validation, "repair_benchmark_to_grouped_breakdown")
    assert not hasattr(validation, "is_absolute_totals_benchmark_request")
    assert not hasattr(normalize_result_shape, "__wrapped__")
    import src.planning.shape as shape
    assert not hasattr(shape, "add_average_comparison_fact")
    assert not hasattr(shape, "_comparison_target_category")
