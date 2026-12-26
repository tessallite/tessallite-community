"""Power BI's table and matrix queries answered as Analysis Services answers them (Bug-10554).

Power BI Desktop writes a two-column table as ``ROLLUPADDISSUBTOTAL(ROLLUPGROUP(...))``
under ``TOPN``, and a matrix as a batch of three ``EVALUATE``s over one
``SUMMARIZECOLUMNS`` shaped by ``FILTER``, ``SELECTCOLUMNS``, ``SUMMARIZE``,
``NATURALLEFTOUTERJOIN``, ``SUBSTITUTEWITHINDEX``, ``TOPN`` and scalar
variables. The queries in ``fixtures/tabular_reference_pbi`` are the ones
Power BI sent to the gateway (and probes of the same functions); their answers
were captured from the Analysis Services engine shipped with Power BI Desktop
over the same one-table model (``work/issue-group-28-evidence/p6-reference/``).
Each query is planned by the gateway's translator, its governed statements run
on SQLite over that table, and every result set is compared with the engine's:
columns, types and cells.

``fixtures/tabular_reference_pbi/visuals`` holds the queries Power BI Desktop
sent for every visual of the generated report (``tests/powerbi-xmla``), the
engine's answers over the reference model, and that model's rows (``rows.json``).

Test escape: only single-field visuals were ever compared; the multi-field forms
were refused. Guard: this module. Tier: T3 (numbers of a client's answer).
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

from src.dax.dax_ast import parse_queries
from src.dax.dax_plan import plan_dax_batch
from src.dax.mdx_execute import _mdx_strip_literals_and_comments
from src.dax.tabular_model import dax_cell

REF = Path(__file__).parent / "fixtures" / "tabular_reference_pbi"
VISUALS = REF / "visuals"
_XSD = "{http://www.w3.org/2001/XMLSchema}"
_ROWSET = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
_FIELD = "{urn:schemas-microsoft-com:xml-sql}field"
_TYPES = {"long": "int64", "double": "double", "string": "string", "boolean": "boolean",
          "dateTime": "datetime"}
_DATA_TYPES = {"string": "varchar", "boolean": "boolean", "date": "date", "integer": "integer"}

CASES = ([pytest.param(REF, p.stem, id=p.stem) for p in sorted(REF.glob("*.dax"))]
         + [pytest.param(VISUALS, p.stem, id=f"visuals/{p.stem}") for p in sorted(VISUALS.glob("*.dax"))])


def _dataset(folder: Path):
    """``(columns, rows, dimensions, measures)`` of a reference model."""
    if folder == REF:
        # The probe model (model.json): its DATATABLE rows.
        model = json.loads((REF / "model.json").read_text(encoding="utf-8"))
        table = model["createOrReplace"]["database"]["model"]["tables"][0]
        expression = table["partitions"][0]["source"]["expression"]
        rows = [(a, b, c, float(v)) for a, b, c, v in
                re.findall(r'\{"([^"]*)","([^"]*)","([^"]*)",([\d.]+)\}', expression)]
        columns = [("account_type", "string"), ("auth_method", "string"), ("country", "string"),
                   ("base_amount", "double")]
        measures = {"base_amount": "sum"}
    else:
        data = json.loads((folder / "rows.json").read_text(encoding="utf-8"))
        columns = [tuple(c) for c in data["columns"]]
        measures = data["measures"]
        rows = [tuple(r[name] for name, _t in columns) for r in data["rows"]]
    dimensions = [{"id": f"d{i}", "name": name, "data_type": _DATA_TYPES[kind], "source_column_id": f"c{i}"}
                  for i, (name, kind) in enumerate(columns) if name not in measures]
    measures_meta = [{"id": f"m{i}", "name": name, "default_agg": agg} for i, (name, agg) in enumerate(measures.items())]
    return columns, rows, dimensions, measures_meta


def _answers(folder: Path, name: str) -> list[tuple[list[tuple[str, str]], list[dict]]]:
    """Every result set of the engine's answer: its columns and rows."""
    text = (folder / f"{name}.xml").read_text(encoding="utf-8-sig")
    out = []
    for root_xml in re.findall(r"<root\b.*?</root>", text, re.S):
        root = ET.fromstring(root_xml)
        row_type = next(t for t in root.iter(f"{_XSD}complexType") if t.get("name") == "row")
        elements = [(e.get(_FIELD), e.get("name"), _TYPES[e.get("type").split(":")[-1]])
                    for e in row_type.iter(f"{_XSD}element")]
        rows = []
        for r in root.findall(f"{_ROWSET}row"):
            cells = {c.tag.replace(_ROWSET, ""): c.text for c in r}
            rows.append({field: _value(cells.get(element)) for field, element, _t in elements})
        out.append(([(field, kind) for field, _e, kind in elements], rows))
    return out


def _value(text):
    """A cell as comparable text. Numbers are rounded to 6 decimals: the
    engine and SQLite add the same doubles in a different order."""
    if text is None or text in ("true", "false"):
        return text
    try:
        return round(float(text), 6)
    except ValueError:
        return text


async def _answer(statement: str, folder: Path = REF):
    columns, rows, dimensions, measures = _dataset(folder)
    db = sqlite3.connect(":memory:")
    db.execute(f"CREATE TABLE modely ({', '.join(f'{chr(34)}{name}{chr(34)}' for name, _t in columns)})")
    db.executemany(f"INSERT INTO modely VALUES ({', '.join('?' for _ in columns)})", rows)
    seen: list[str] = []

    async def execute(sql):
        seen.append(sql)
        cursor = db.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    # The Execute handler blanks comments before planning (Bug-8720); so does this.
    statement = _mdx_strip_literals_and_comments(statement, comments_only=True)
    queries = plan_dax_batch(statement, table_name="modely", measures_meta=measures,
                             dimensions_meta=dimensions, hierarchy_meta=[], model_slug="modely")
    out = []
    for query in queries:
        rows = await query.answer(execute)
        out.append((query.columns(), [{f: _value(dax_cell(r.get(f), t)) for f, t in query.columns()}
                                      for r in rows]))
    return out, seen


@pytest.mark.parametrize("folder, name", CASES)
def test_answers_equal_the_analysis_services_engine(folder, name):
    statement = (folder / f"{name}.dax").read_text(encoding="utf-8")
    expected = _answers(folder, name)
    got, _seen = asyncio.run(_answer(statement, folder))
    ordered = [bool(q.order_by) for q in parse_queries(
        _mdx_strip_literals_and_comments(statement, comments_only=True))]
    assert len(got) == len(expected)
    for (columns, rows), (ref_columns, ref_rows), in_order in zip(got, expected, ordered):
        assert columns == ref_columns
        if in_order:
            assert rows == ref_rows
        else:
            assert sorted(map(repr, rows)) == sorted(map(repr, ref_rows))


def test_the_matrix_reads_its_governed_table_once():
    """The three EVALUATEs of Power BI's matrix share one SUMMARIZECOLUMNS:
    the router is asked one statement per subtotal grain, once."""
    _got, seen = asyncio.run(_answer((REF / "pbi_matrix.dax").read_text(encoding="utf-8")))
    assert len(seen) == len(set(seen)) == 2  # account_type x auth_method, and account_type
    assert all(s.startswith("SELECT ") and ' FROM "modely"' in s for s in seen)


@pytest.mark.parametrize("dax, reason", [
    ('DEFINE VAR __T = SUMMARIZECOLUMNS(ROLLUPADDISSUBTOTAL(modely[account_type], "t"), "m", [base_amount]) '
     'EVALUATE FILTER(__T, [base_amount] > 1 && [m] > 1)', "measure \\[base_amount\\] over the rows"),
    ('DEFINE VAR __T = SUMMARIZECOLUMNS(modely[account_type], "m", [base_amount]) '
     'EVALUATE NATURALLEFTOUTERJOIN(__T, ROW("x", 1))', "no column in common"),
    ('DEFINE VAR __T = SUMMARIZECOLUMNS(modely[account_type], "m", [base_amount]) '
     'EVALUATE SUMMARIZE(__T, modely[account_type], "n", COUNTROWS(__T))', "table.s columns only"),
])
def test_what_table_functions_cannot_answer_is_refused_with_the_reason(dax, reason):
    with pytest.raises(ValueError, match=reason):
        asyncio.run(_answer(dax))
