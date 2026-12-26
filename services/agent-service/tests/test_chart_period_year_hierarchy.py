"""Chart year pairing follows declared time-hierarchy membership."""

from src.planning.model_first import year_dimension_for_part


class _Profile:
    dimension_names = [
        "order_year",
        "order_month",
        "birth_year",
        "birth_month",
        "loose_month",
    ]
    hierarchies = [
        {
            "kind": "time",
            "date_dimension": "order_date",
            "levels": [
                {"dimension": "order_year", "time_unit": "year"},
                {"dimension": "order_month", "time_unit": "month"},
            ],
        },
        {
            "kind": "time",
            "date_dimension": "birth_date",
            "levels": [
                {"dimension": "birth_year", "time_unit": "year"},
                {"dimension": "birth_month", "time_unit": "month"},
            ],
        },
        {
            "kind": "regular",
            "levels": [
                {"dimension": "loose_year", "time_unit": "year"},
                {"dimension": "loose_month", "time_unit": "month"},
            ],
        },
    ]

    @property
    def dimension_definitions(self):
        raise AssertionError("chart year pairing must not inspect calculated-field definitions")


def test_chart_year_pair_comes_only_from_the_same_declared_time_hierarchy():
    profile = _Profile()

    assert year_dimension_for_part("order_month", profile) == "order_year"
    assert year_dimension_for_part("birth_month", profile) == "birth_year"
    assert year_dimension_for_part("loose_month", profile) is None
