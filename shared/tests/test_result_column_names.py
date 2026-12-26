"""The duplicate result-column naming policy preserves each positional value."""
import pytest

from shared.result_column_names import (
    disambiguate_column_names,
)


def test_repeats_named_by_the_executor_get_distinct_labels():
    produced = ["x", "x", "y", "x"]
    renamed = disambiguate_column_names(produced)
    assert renamed == ["x", "x_1", "y", "x_2"]


@pytest.mark.parametrize("produced, renamed", [
    # A column already named like a repeat keeps its name; the repeat takes the next free one.
    (["x", "x", "x_1"], ["x", "x_2", "x_1"]),
    (["x_1", "x", "x"], ["x_1", "x", "x_2"]),
    (["x", "x", "x"], ["x", "x_1", "x_2"]),
])
def test_every_position_keeps_a_name_of_its_own(produced, renamed):
    from shared.result_column_names import _disambiguate_columns

    values = tuple(range(10, 10 + len(produced)))
    rows, names = _disambiguate_columns([], produced, [values])
    assert names == renamed
    assert [rows[0][name] for name in names] == list(values)
