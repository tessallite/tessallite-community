"""DAX answers equal the Analysis Services engine's for the same model (Bug-10554).

The reference model (``work/issue-group-28-evidence/p2p3-reference/model.tmsl.json``)
is loaded as Tessallite sees a model: one table whose rows are the sales rows
with their product and date attributes. Each reference query is planned by the
gateway's DAX translator; every governed statement it produces is executed on
SQLite over that table (the SQL translated by sqlglot, as the router renders
it for a source), and the answer is compared with the captured answer of the
engine shipped with Power BI Desktop (``fixtures/tabular_reference``).

Test escape: DAX answers were never compared with Analysis Services; the
earlier translator flattened totals, filters and contexts. Guard: this module.
Tier: T3 (numbers of a client's answer).
"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import sqlglot

from src.dax.dax_plan import plan_dax
from src.dax.tabular_model import dax_cell

REF = Path(__file__).parent / "fixtures" / "tabular_reference"
QUERIES = json.loads((REF / "queries.json").read_text(encoding="utf-8"))
_XSD = "{http://www.w3.org/2001/XMLSchema}"
_ROWSET = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
_FIELD = "{urn:schemas-microsoft-com:xml-sql}field"

DIMENSIONS = [
    {"id": f"d{i}", "name": name, "data_type": data_type, "source_column_id": f"c{i}"}
    for i, (name, data_type) in enumerate([
        ("Date", "date"), ("Year", "integer"), ("Month", "varchar"), ("Category", "varchar"),
        ("Product Name", "varchar"), ("Shipped", "boolean"),
    ])
]
MEASURES = [
    {"id": "m1", "name": "Total Sales", "default_agg": "sum"},
    {"id": "m2", "name": "Units", "default_agg": "sum"},
    {"id": "m3", "name": "Avg Rate", "default_agg": "avg"},
]
# Sales rows with their product and date attributes (model.tmsl.json).
ROWS = [
    ("2024-01-15", 2024, "Jan", "Bikes", "Road", 1, 100.5, 2, 0.25),
    ("2024-02-15", 2024, "Feb", "Bikes", "Mountain", 0, 250, 1, 0.5),
    ("2025-01-15", 2025, "Jan", "Gear", "Helmet", 1, 40, 4, 1.5),
    ("2025-01-15", 2025, "Jan", "Bikes", "Road", 1, 60, 1, None),
]

# Analysis Services crosses group columns of DIFFERENT tables; Tessallite's one
# table has only the combinations that exist, which is what Analysis Services
# returns for one table. Not comparable: p4_groupby_only.
CASES = [n for n in QUERIES if n not in ("p4_groupby_only",)]


def _one_table(statement: str) -> str:
    """The reference model's three tables named as Tessallite's one table
    (answer 10). The reference queries filter one table at a time, so ALL('T')
    removes the same filters on either model."""
    return re.sub(r"'(?:Product|Date|Sales)'", "'Ref'", statement)


def _database() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.execute(
        'CREATE TABLE ref ("Date" TEXT, "Year" INTEGER, "Month" TEXT, "Category" TEXT, '
        '"Product Name" TEXT, "Shipped" INTEGER, "Total Sales" REAL, "Units" INTEGER, "Avg Rate" REAL)'
    )
    db.executemany("INSERT INTO ref VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", ROWS)
    return db


def _executor(db: sqlite3.Connection, seen: list[str]):
    async def execute(sql: str):
        seen.append(sql)
        rendered = sqlglot.transpile(sql, read="postgres", write="sqlite")[0]
        cursor = db.execute(rendered)
        columns = [d[0] for d in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
    return execute


def _reference(name: str):
    root = ET.fromstring((REF / f"{name}.xml").read_text(encoding="utf-8-sig"))
    row_type = next(t for t in root.iter(f"{_XSD}complexType") if t.get("name") == "row")
    columns = [(e.get(_FIELD), e.get("name"), e.get("type").split(":")[-1])
               for e in row_type.iter(f"{_XSD}element")]
    rows = [{c.tag.replace(_ROWSET, ""): c.text for c in r} for r in root.findall(f"{_ROWSET}row")]
    return columns, [[row.get(element) for _f, element, _t in columns] for row in rows]


def _column(field: str) -> str:
    return field[field.index("["):]  # the reference names its tables; ours is one


def _wire(value, type_key):
    """A cell as the gateway sends it, comparable with the reference text."""
    text = dax_cell(value, type_key)
    if text is None or text in ("INF", "-INF", "NaN"):
        return text
    try:
        return round(float(text), 9)
    except ValueError:
        return text


def _ref(text):
    if text is None or text in ("INF", "-INF", "NaN", "true", "false"):
        return text
    try:
        return round(float(text), 9)
    except ValueError:
        return text


@pytest.mark.parametrize("name", CASES)
def test_answer_equals_the_reference_engine(name):
    statement = QUERIES[name]
    plan = plan_dax(
        _one_table(statement), table_name="Ref", measures_meta=MEASURES, dimensions_meta=DIMENSIONS,
        hierarchy_meta=[], model_slug="ref",
    )
    seen: list[str] = []
    rows = asyncio.run(plan.answer(_executor(_database(), seen)))
    ref_columns, ref_rows = _reference(name)

    assert [_column(f) for f, _t in plan.columns()] == [_column(f) for f, _e, _t in ref_columns]
    numeric = {"long", "double", "decimal"}
    for (_f, ours), (_rf, _e, theirs) in zip(plan.columns(), ref_columns):
        assert (_xsd(ours) in numeric and theirs in numeric) or _xsd(ours) == theirs, name

    got = [[_wire(row[f], t) for f, t in plan.columns()] for row in rows]
    want = [[_ref(v) for v in row] for row in ref_rows]
    if "ORDER BY" not in statement.upper() and "TOPN" not in statement.upper():
        got, want = sorted(got, key=repr), sorted(want, key=repr)
    assert got == want, (name, seen)


def _xsd(type_key: str) -> str:
    return {"string": "string", "int64": "long", "double": "double",
            "datetime": "dateTime", "boolean": "boolean"}[type_key]


def test_text_model_measure_if_and_countx_keep_native_wire_types(monkeypatch):
    """Bug-12493: native engine 17.0.61.24 emits String/Beta and Int64/2."""
    from unittest.mock import AsyncMock
    from src.dax import xmla_server

    monkeypatch.setattr(xmla_server, "_tabular_table_name", AsyncMock(return_value="Sales"))
    db = sqlite3.connect(":memory:")
    db.execute('CREATE TABLE sales ("Label" TEXT, "LabelMeasure" TEXT)')
    db.executemany('INSERT INTO sales VALUES (?, ?)', [("Alpha", "Alpha"), ("Beta", "Beta")])

    async def execute(**kwargs):
        cursor = db.execute(sqlglot.transpile(kwargs["sql"], read="postgres", write="sqlite")[0])
        columns = [item[0] for item in cursor.description]
        return {"rows": [dict(zip(columns, row)) for row in cursor.fetchall()]}

    try:
        response = asyncio.run(xmla_server._dax_answer(
            'EVALUATE ROW("t",IF(TRUE(),[LabelMeasure],BLANK()),"c",COUNTX(VALUES(\'Sales\'[Label]),1))',
            execute_query_fn=execute, model_id="model", tenant_slug="tenant", jwt_token="caller",
            persona_id=None, include_hidden=False,
            measures_meta=[{"id": "label", "name": "LabelMeasure", "default_agg": "max", "data_type": "text"}],
            dimensions_meta=[{"id": "label-dim", "name": "Label", "data_type": "text", "source_column_id": "label-column"}],
            hierarchy_defs=[], model_slug="sales", session_id="",
        ))
    finally:
        db.close()
    root = ET.fromstring(response.body)
    row_type = next(node for node in root.iter(_XSD + "complexType") if node.get("name") == "row")
    columns = [(node.get(_FIELD), node.get("name"), node.get("type").split(":")[-1])
               for node in row_type.iter(_XSD + "element")]
    native_columns, native_rows = _reference("group3_text_model_measure")
    assert columns == native_columns
    assert [[row.findtext(_ROWSET + element) for _field, element, _type in columns]
            for row in root.findall(".//" + _ROWSET + "row")] == native_rows


def test_every_statement_is_one_plain_select():
    """Constitution 2.4 / the persona gate: no subquery, join or set operation."""
    for name in CASES:
        plan = plan_dax(
            _one_table(QUERIES[name]), table_name="Ref", measures_meta=MEASURES,
            dimensions_meta=DIMENSIONS, hierarchy_meta=[], model_slug="ref",
        )
        seen: list[str] = []
        asyncio.run(plan.answer(_executor(_database(), seen)))
        for sql in seen:
            tree = sqlglot.parse_one(sql, read="postgres")
            assert not list(tree.find_all(sqlglot.exp.Subquery)), sql
            assert not list(tree.find_all(sqlglot.exp.Join)), sql
            assert [t.name for t in tree.find_all(sqlglot.exp.Table)] == ["ref"], sql
