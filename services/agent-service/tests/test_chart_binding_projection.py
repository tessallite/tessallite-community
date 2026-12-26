from src.charts.binding import project_for_chart


def test_swapped_matrix_axes_change_column_order():
    cols = ["region", "product", "revenue"]
    rows = [["EU", "A", 1], ["EU", "B", 2]]
    out_cols, out_rows, note = project_for_chart(
        "stacked_bar", {"x": "product", "series": "region", "y": "revenue"}, cols, rows,
    )
    assert note is None
    assert out_cols == ["product", "region", "revenue"]
    assert out_rows[0] == ["A", "EU", 1]


def test_missing_bound_column_keeps_canonical_layout():
    cols = ["region", "revenue"]
    out_cols, _rows, note = project_for_chart("bar", {"x": "country", "y": "revenue"}, cols, [["EU", 1]])
    assert out_cols == cols
    assert note == "binding_column_missing:country"


def test_kpi_and_table_are_untouched():
    cols = ["revenue"]
    assert project_for_chart("kpi", {"value": "revenue"}, cols, [[1]]) == (cols, [[1]], None)
    assert project_for_chart(None, {"x": "a"}, cols, [[1]]) == (cols, [[1]], None)


def test_h_bar_keeps_the_category_label_in_the_first_column():
    """ranking_top binds x=value and y=category because a horizontal bar's x axis
    is the measure. Both renderers are label-first, so the projection must emit
    the category column first."""
    cols = ["region", "revenue"]
    rows = [["EU", 500], ["US", 400]]
    out_cols, out_rows, note = project_for_chart(
        "h_bar", {"y": "region", "x": "revenue"}, cols, rows,
    )
    assert note is None
    assert out_cols == ["region", "revenue"]
    assert out_rows[0] == ["EU", 500]


def test_projected_h_bar_renders_sized_bars_labelled_by_category():
    """The positional layout is only correct if the real renderer draws it. An
    inverted layout yields bars of --size: 0.0 labelled with the measure."""
    from src.charts.renderer import render_chart

    cols, rows, note = project_for_chart(
        "h_bar", {"y": "region", "x": "revenue"},
        ["region", "revenue"], [["EU", 500], ["US", 400]],
    )
    assert note is None
    html = render_chart("h_bar", cols, rows, include_table=False)
    assert '<th scope="row">EU</th>' in html
    assert "--size: 1.0" in html
    assert "--size: 0.0" not in html
