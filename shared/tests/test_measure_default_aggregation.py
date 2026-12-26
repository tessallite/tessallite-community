"""The function a client writes around a measure when the user chose none."""
import pytest

from shared.schemas.measure_kinds import default_aggregation


@pytest.mark.parametrize("measure,expected", [
    ({"measure_type": "standard", "default_agg": "count"}, "count"),
    ({"measure_type": "calculated", "calc_agg_mode": "per_row_then_aggregate", "default_agg": "count"}, "count"),
    ({"measure_type": "calculated", "calc_agg_mode": "expression_as_written", "default_agg": "count"}, "sum"),
    ({"measure_type": "calculated", "default_agg": "count_distinct"}, "sum"),
    ({"measure_type": "standard"}, "sum"),
], ids=["plain", "per row", "as written", "as written, mode not stated", "nothing stated"])
def test_a_measure_calculated_as_written_is_read_as_its_value(measure, expected):
    """Bug-19739: Excel, KPIs and named sets write this function around the
    measure. COUNT around a completed value answers 1, not the value."""
    assert default_aggregation(measure) == expected
