"""Bug-12135 / constitution 8.5: XMLA measure types follow Analysis Services.

Analysis Services gives a measure the type of its source column: a SUM, MIN or
MAX over a whole-number column, and any COUNT, is BigInt (DBTYPE_I8, exact
64-bit). Decimal inputs, averages and calculated measures generally use Double.
A BigInt cell is written exactly as xsd:long, never through a float.
"""
from decimal import Decimal

import pytest

from src.dax.mdschema import measure_data_type
from src.dax.mdx_execute import NumericCellTypeError, _numeric_value_xml, _build_real_cell_data


@pytest.mark.parametrize("measure, expected", [
    ({"default_agg": "sum", "data_type": "bigint"}, "20"),
    ({"default_agg": "sum", "data_type": "numeric", "source_column_data_type": "BIGINT"}, "20"),
    ({"default_agg": "min", "data_type": "numeric", "source_column_data_type": "INT64"}, "20"),
    ({"default_agg": "max", "data_type": "bigint", "source_column_data_type": "DECIMAL(18,2)"}, "5"),
    ({"default_agg": "avg", "data_type": "numeric", "source_column_data_type": "BIGINT"}, "5"),
    ({"default_agg": "sum", "data_type": "numeric", "source_column_data_type": "BIGINT", "variant_kind": "yoy_pct"}, "5"),
    ({"default_agg": "max", "data_type": "INT64"}, "20"),
    ({"default_agg": "count", "data_type": "text"}, "20"),
    ({"default_agg": "count_distinct", "data_type": "uuid"}, "20"),
    ({"default_agg": "sum", "data_type": "numeric(18,2)"}, "5"),
    ({"default_agg": "sum", "data_type": "double precision"}, "5"),
    ({"default_agg": "avg", "data_type": "integer"}, "5"),
    ({"default_agg": "sum", "data_type": "integer", "measure_type": "calculated"}, "5"),
    ({"default_agg": "sum", "data_type": "integer", "variant_kind": "yoy_pct"}, "5"),
    ({"default_agg": "sum", "data_type": None}, "5"),
    ({"default_agg": "min", "xmla_data_type": "string"}, "130"),
])
def test_measure_type_follows_analysis_services(measure, expected):
    assert measure_data_type(measure) == expected


@pytest.mark.parametrize("value", [2 ** 60 + 1, "1152921504606846977", Decimal("1152921504606846977")])
def test_a_bigint_cell_keeps_every_digit(value):
    xml, _fmt = _numeric_value_xml(value, "20")
    assert xml == '<Value xsi:type="xsd:long">1152921504606846977</Value>'


def test_a_double_measure_stays_double():
    xml, fval = _numeric_value_xml("12.5", "5")
    assert xml == '<Value xsi:type="xsd:double">12.5</Value>'
    assert fval == 12.5


@pytest.mark.parametrize("source,agg,variant,balance,expected", [
    ("money", "sum", None, None, "6"), ("SMALLMONEY", "max", None, None, "6"),
    ("money", "min", None, None, "6"), ("money", "avg", None, None, "5"),
    ("money", "count", None, None, "20"), ("numeric(19,4)", "sum", None, None, "5"),
    ("money", "sum", "prior_year", None, "6"), ("money", "min", "ytd", None, "6"),
    ("money", "sum", "yoy_growth", None, "6"), ("bigint", "sum", "yoy_growth", None, "20"),
    ("money", "avg", "yoy_growth", None, "5"),
    ("money", "avg", "prior_year", None, "5"), ("money", "sum", "yoy_growth_pct", None, "5"),
    ("money", "sum", "lag", "avg_of_children", "5"),
])
def test_money_aggregation_type_agrees_in_discover_and_execute(source, agg, variant, balance, expected):
    """Bug-15886, Bug-13687: the original measure type survives Discover and Execute."""
    from src.dax.mdschema import _rows_columns, _rows_measures

    value = {"6": "900719925474099.1234", "20": "9007199254740993", "5": "12.5"}[expected]
    meta = [{"name": "Amount", "source_column_data_type": source, "default_agg": agg,
             "variant_kind": variant, "semi_additive_behavior": balance}]
    assert _rows_columns("Sales", meta, [])[0]["DATA_TYPE"] == expected
    measure = _rows_measures("Sales", meta)[0]
    assert measure["DATA_TYPE"] == expected
    if expected == "6":
        assert (measure["NUMERIC_PRECISION"], measure["NUMERIC_SCALE"]) == ("19", "4")
    xml = _build_real_cell_data(
        [], [], [], [], ["Amount"], "Amount", [{"Amount": value}], [], measures_meta=meta,
    )
    wire_type = {"6": "decimal", "5": "double", "20": "long"}[expected]
    assert f'<Value xsi:type="xsd:{wire_type}">{value}</Value>' in xml


@pytest.mark.parametrize("value", ["922337203685477.5808", "-922337203685477.5809", "1.00001", "NaN"])
def test_currency_outside_its_range_or_scale_returns_a_cell_error(value):
    meta = [{"name": "Amount", "source_column_data_type": "money"}]
    xml = _build_real_cell_data(
        [], [], [], [], ["Amount"], "Amount", [{"Amount": value}], [], measures_meta=meta,
    )
    assert '<Cell CellOrdinal="0"><Value><Error>' in xml and "four decimal places" in xml


@pytest.mark.parametrize("value, expected", [
    (float("nan"), "NaN"), (float("inf"), "INF"), (float("-inf"), "-INF"),
])
def test_double_cell_uses_xml_schema_nonfinite_spelling(value, expected):
    assert _numeric_value_xml(value, "5")[0] == (
        f'<Value xsi:type="xsd:double">{expected}</Value>'
    )


@pytest.mark.parametrize("value", ["12.5", 2 ** 64, -(2 ** 63) - 1, "NaN", "Infinity", True])
def test_f5_invalid_bigint_is_an_explicit_type_error(value):
    with pytest.raises(NumericCellTypeError, match="signed 64-bit whole number"):
        _numeric_value_xml(value, "20")


@pytest.mark.parametrize("value", [-(2 ** 63), 2 ** 63 - 1])
def test_f5_int64_boundaries_keep_all_digits(value):
    assert _numeric_value_xml(value, "20")[0] == f'<Value xsi:type="xsd:long">{value}</Value>'


@pytest.mark.parametrize("builder", ["real", "cross", "mirror", "subtotal"])
def test_f5_xmla_emits_a_cell_error_instead_of_changing_bigint_to_double(builder):
    from src.dax.mdx_execute import (
        _build_cross_axis_subtotal_cell_data, _build_mirror_subtotal_cell_data, _build_subtotal_cell_data,
    )
    rows = [{"qty": Decimal("9223372036854775809")}]
    meta = [{"name": "qty", "default_agg": "sum", "data_type": "bigint"}]
    if builder == "real":
        xml = _build_real_cell_data([], [], [], [], ["qty"], "qty", rows, [], measures_meta=meta)
    elif builder == "cross":
        xml = _build_cross_axis_subtotal_cell_data(rows, [[]], [[]], ["qty"], "qty", measures_meta=meta)
    elif builder == "mirror":
        xml, _tuples = _build_mirror_subtotal_cell_data(rows, [{"uname": "all"}], [], ["qty"], "qty", False, measures_meta=meta)
    else:
        xml = _build_subtotal_cell_data(rows, [], ["qty"], "qty", measures_meta=meta)
    assert '<Cell CellOrdinal="0"><Value><Error>' in xml and "signed 64-bit whole number" in xml
    assert 'xsd:double' not in xml and 'xsd:string' not in xml


@pytest.mark.asyncio
async def test_f5_postgres_bigint_sum_exceeds_xmla_bigint_range_without_rounding():
    import os
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    url = os.environ.get("SYSTEM_DATABASE_URL")
    if not url:
        pytest.skip("Requires disposable PostgreSQL provisioned by run-like-ci gateway")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            value = (await conn.execute(text(
                "SELECT SUM(x) FROM (VALUES (9223372036854775807::bigint), (2::bigint)) AS t(x)"
            ))).scalar_one()
            assert value == Decimal("9223372036854775809")
            with pytest.raises(NumericCellTypeError, match="signed 64-bit whole number"):
                _numeric_value_xml(value, "20")
    finally:
        await engine.dispose()
