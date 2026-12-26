"""Bug-10945: a prior-period measure has no value at a grand total.

With years on Rows and a prior-year measure in Values, the Grand Total grain
has no period, so the query-router answers that grain with its typed outcome
``measure_undefined_at_grain``. That used to fail the whole PivotTable ("A
required subtotal query failed"). The measure's cell at that grain is now
empty, the other measures keep their totals, and every other failure -- a
security refusal above all -- still fails the whole result.

Test escape: subtotal tests used additive measures only; the real-Excel
scenarios never put a period-comparison measure beside a grand total.
Guard: this file and tests/excel-xmla scenario 38. Tier: T2.
"""
from __future__ import annotations

import re

import pytest
from defusedxml import ElementTree as ET

from src.dax import xmla_server
from src.dax.member_uname import member_key_paths_equal, parse_member_uname
from src.router_client import MEASURE_UNDEFINED_AT_GRAIN, QueryRouterError

_PRIOR = "Amount prior_year"
# The router's reason: it names the measure and says what to add.
_NO_PERIOD = (
    f"Time-comparison measure '{_PRIOR}' needs a date field on the report. "
    "Add a period of its date (for example the year or the month) to the "
    "report."
)
# What the user is told: the measure as the field list shows it, then the
# router's reason.
_REASON = f"Prior-year amount: {_NO_PERIOD}"

# year -> quarter -> (Amount, Amount prior_year)
_FACTS = {
    2024: {1: (10.0, None), 2: (20.0, None)},
    2025: {1: (30.0, 10.0), 2: (40.0, 20.0)},
}


def _statement(measures: list[str], non_empty: bool = True) -> str:
    axis0 = ", ".join(f"[Measures].[{m}]" for m in measures)
    return (
        f"SELECT {{{axis0}}} ON COLUMNS, "
        f"{'NON EMPTY ' if non_empty else ''}"
        "Hierarchize({[Cal].[Cal].Members}) ON ROWS FROM [m]"
    )


def _total(values):
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def _rows_for(sql: str) -> dict:
    """The governed answer at the grain *sql* groups by."""
    by_year, by_quarter = '"year"' in sql, '"quarter"' in sql
    wanted = [m for m in ("Amount", _PRIOR) if f'"{m}"' in sql]
    if _PRIOR in wanted and not by_year:
        # What the router answers when the grain holds no period.
        raise QueryRouterError(
            _NO_PERIOD, 422,
            error_type=MEASURE_UNDEFINED_AT_GRAIN, measures=(_PRIOR,),
        )
    rows = []
    if by_quarter:
        for year, quarters in _FACTS.items():
            for quarter, (amount, prior) in quarters.items():
                rows.append({"year": year, "quarter": quarter,
                             "Amount": amount, _PRIOR: prior})
    elif by_year:
        for year, quarters in _FACTS.items():
            rows.append({
                "year": year,
                "Amount": _total(a for a, _p in quarters.values()),
                _PRIOR: _total(p for _a, p in quarters.values()),
            })
    else:
        rows.append({"Amount": _total(
            a for quarters in _FACTS.values() for a, _p in quarters.values()
        )})
    columns = [c for c in ("year", "quarter") if c in rows[0]] + wanted
    return {
        "columns": columns,
        "rows": [{c: row.get(c) for c in columns} for row in rows],
        # Every router answer states its completeness and its deployment.
        "truncated": False,
        "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1,
    }


async def _run(
    monkeypatch, measures: list[str], answer=_rows_for, non_empty: bool = True,
    statement: str | None = None, nested: bool = False,
):
    sent: list[str] = []

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", None, None

    async def fake_resolve_model_slug(*a, **kw):
        return "m"

    async def fake_measures(*a, **kw):
        return [
            {"id": "m1", "name": "Amount", "default_agg": "sum"},
            {"id": "m2", "name": _PRIOR, "display_name": "Prior-year amount",
             "default_agg": "sum",
             "variant_kind": "prior_year", "variant_of_measure_id": "m1"},
        ]

    async def fake_dims(*a, **kw):
        return [
            {"id": "d1", "name": "year", "source_column_id": "c1",
             "dimension_kind": "time", "is_time_dim": True},
            {"id": "d2", "name": "quarter", "source_column_id": "c2",
             "dimension_kind": "time", "is_time_dim": True},
            {"id": "d3", "name": "region", "source_column_id": "c3"},
        ]

    async def fake_hiers(*a, **kw):
        return [{"name": "Cal", "levels": [
            {"name": "year", "ordinal": 0, "key_attribute_id": "c1"},
            {"name": "quarter", "ordinal": 1, "key_attribute_id": "c2"},
        ]}]

    async def fake_empty(*a, **kw):
        return []

    async def fake_execute_query(sql, model_id, tenant_slug, jwt_token,
                                 protocol="dax", **_kw):
        sent.append(sql)
        return answer(sql)

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", fake_resolve_model_slug)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_dims)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_hiers)
    monkeypatch.setattr(xmla_server, "get_model_named_sets", fake_empty)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)

    envelope = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body><Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
    <Command><Statement>{statement or _statement(measures, non_empty)}</Statement></Command>
    <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
  </Execute></soap:Body>
</soap:Envelope>"""
    method_el = xmla_server._find_method(ET.fromstring(envelope))
    resp = await xmla_server._handle_execute(
        method_el, tenant_slug="demo", jwt_token="tok", session_id="",
        nested=nested,
    )
    return resp.body.decode("utf-8", "replace"), sent


def _grid(body: str) -> dict[tuple[str, str], float | None]:
    """``{(row member unique name, measure): value}``; an empty cell is None."""
    axes = dict(re.findall(r'<Axis name="(Axis\d)">(.*?)</Axis>', body, re.DOTALL))
    measures = [
        re.search(r"\[Measures\]\.\[(.*?)\]", uname).group(1)
        for uname in re.findall(r"<UName>(.*?)</UName>", axes["Axis0"])
    ]
    rows = [
        uname.replace("&amp;", "&")
        for uname in re.findall(r"<UName>(.*?)</UName>", axes["Axis1"])
    ]
    cells = {
        int(ordinal): (
            None if 'xsi:nil="true"' in cell
            else float(re.search(r"<Value[^>]*>(.*?)</Value>", cell).group(1))
        )
        for ordinal, cell in re.findall(
            r'<Cell CellOrdinal="(\d+)">(.*?)</Cell>', body, re.DOTALL,
        )
    }
    return {
        (row, measure): cells.get(r * len(measures) + c)
        for r, row in enumerate(rows)
        for c, measure in enumerate(measures)
    }


def _row(grid, level: str, path: tuple = ()) -> str:
    matches = set()
    for row, _measure in grid:
        _hier, member_level, grammar, keys = parse_member_uname(row)
        if level == "All" and grammar == "all":
            matches.add(row)
        elif member_level == level and grammar == "key" and member_key_paths_equal(keys, list(path)):
            matches.add(row)
    assert len(matches) == 1, (level, path, sorted({row for row, _m in grid}))
    return matches.pop()


@pytest.mark.asyncio
async def test_a_percentage_is_empty_when_its_period_total_is_undefined(monkeypatch):
    def answer(sql):
        return {
            **_rows_for(sql),
            "executed_deployed_version_id": "version",
            "executed_deploy_epoch": 1,
        }

    body, sent = await _run(
        monkeypatch, [], answer=answer,
        statement=(
            f"WITH MEMBER [Measures].[Share] AS '[Measures].[{_PRIOR}] / "
            f"([Measures].[{_PRIOR}], [Cal].[Cal].[All])' "
            + _statement(["Amount", "Share"])
        ),
    )
    assert "Fault" not in body, body
    assert f'SELECT "{_PRIOR}" FROM "m" GROUP BY ()' in sent
    grid = _grid(body)
    assert grid[(_row(grid, "quarter", (2025, 1)), "Amount")] == 30.0
    assert grid[(_row(grid, "quarter", (2025, 1)), "Share")] is None


@pytest.mark.asyncio
async def test_grand_total_of_a_prior_year_measure_is_empty_and_the_rest_is_served(
    monkeypatch,
):
    body, sent = await _run(monkeypatch, ["Amount", _PRIOR])
    assert "Fault" not in body, body
    grid = _grid(body)

    grand = _row(grid, "All")
    # The ordinary measure keeps its grand total; the period figure is empty.
    assert grid[(grand, "Amount")] == 100.0
    assert grid[(grand, _PRIOR)] is None
    # Empty, not an error: the report has a period, the total just has none.
    assert "<Error>" not in body
    # A subtotal that holds a period is the router's own number, untouched.
    y2025 = _row(grid, "year", (2025,))
    assert grid[(y2025, "Amount")] == 70.0
    assert grid[(y2025, _PRIOR)] == 30.0
    y2024 = _row(grid, "year", (2024,))
    assert grid[(y2024, "Amount")] == 30.0
    assert grid[(y2024, _PRIOR)] is None
    # Detail rows are served as before.
    q = _row(grid, "quarter", (2025, 2))
    assert (grid[(q, "Amount")], grid[(q, _PRIOR)]) == (40.0, 20.0)

    # The grand total was asked again for the other measure only, at the same
    # (empty) grouping.
    retried = [s for s in sent if '"year"' not in s and _PRIOR not in s]
    assert retried and all('"Amount"' in s for s in retried), sent


@pytest.mark.asyncio
async def test_grand_total_is_an_empty_cell_when_the_only_measure_is_undefined(
    monkeypatch,
):
    body, sent = await _run(monkeypatch, [_PRIOR], non_empty=False)
    assert "Fault" not in body, body
    grid = _grid(body)
    assert grid[(_row(grid, "All"), _PRIOR)] is None
    assert grid[(_row(grid, "year", (2024,)), _PRIOR)] is None
    assert grid[(_row(grid, "year", (2025,)), _PRIOR)] == 30.0
    # Nothing is left to ask at the grand total: no further query was sent.
    assert all('"year"' in s for s in sent if _PRIOR not in s), sent


def _refuse_grand_total(error: Exception):
    def answer(sql: str) -> dict:
        if '"year"' not in sql:
            raise error
        return _rows_for(sql)
    return answer


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    # A security refusal at one grain is never an empty cell.
    QueryRouterError("Access to column 'amount' is restricted.", 403),
    QueryRouterError(
        "Persona excludes this object.", 403,
        error_type="PERSONA_OBJECT_NOT_INCLUDED",
    ),
    # A refusal that only shares the message text is still a failure.
    QueryRouterError(_NO_PERIOD, 422),
    # So is the typed outcome for a measure this statement did not ask for.
    QueryRouterError(
        _NO_PERIOD, 422,
        error_type=MEASURE_UNDEFINED_AT_GRAIN, measures=("Other measure",),
    ),
    # And the typed label on any status but the router's 422.
    QueryRouterError(
        _NO_PERIOD, 403,
        error_type=MEASURE_UNDEFINED_AT_GRAIN, measures=(_PRIOR,),
    ),
    RuntimeError("source unavailable"),
])
async def test_any_other_grain_failure_still_fails_the_whole_result(
    monkeypatch, error,
):
    body, _sent = await _run(
        monkeypatch, ["Amount", _PRIOR], answer=_refuse_grand_total(error),
    )
    assert "A required subtotal query failed" in body
    assert "<CellData>" not in body


@pytest.mark.asyncio
async def test_a_refusal_of_the_retried_grain_fails_the_whole_result(monkeypatch):
    """The grain asked again without the undefined measure passes through the
    same governed checks; its refusal is not softened either."""
    def answer(sql: str) -> dict:
        if '"year"' not in sql and _PRIOR not in sql:
            raise QueryRouterError("Row security denied this query.", 403)
        return _rows_for(sql)

    body, _sent = await _run(monkeypatch, ["Amount", _PRIOR], answer=answer)
    assert "A required subtotal query failed" in body
    assert "<CellData>" not in body


# --------------------------------------------------------------------------
# The statement's own grain: a report with no period at all (Bug-10966).
#
# A measure the user placed on the report fails the whole statement with the
# router's reason. A calculated member that only reads such a measure reports
# the reason as a cell error and the statement succeeds: Excel asks exactly
# that when a calculated measure is created (SELECT {<new measure>} ON 0 FROM
# [cube]) and abandons the measure if the statement fails.
# --------------------------------------------------------------------------

def _cell_errors(body: str) -> dict[int, tuple[str, str]]:
    """``{ordinal: (error code, description)}`` for every cell that carries an
    XMLA cell error, read from the parsed response."""
    root = ET.fromstring(body)
    out: dict[int, tuple[str, str]] = {}
    for cell in root.iter("{urn:schemas-microsoft-com:xml-analysis:mddataset}Cell"):
        error = cell.find(
            "{urn:schemas-microsoft-com:xml-analysis:mddataset}Value/"
            "{urn:schemas-microsoft-com:xml-analysis:mddataset}Error"
        )
        if error is not None:
            ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
            out[int(cell.get("CellOrdinal"))] = (
                error.findtext(f"{ns}ErrorCode"), error.findtext(f"{ns}Description"),
            )
    return out


def _fault_text(body: str) -> str | None:
    root = ET.fromstring(body)
    for el in root.iter():
        if el.tag.endswith("faultstring"):
            return el.text
    return None


def _no_period_router(sql: str) -> dict:
    """A router that has no period for the prior-year figure anywhere."""
    if f'"{_PRIOR}"' in sql:
        raise QueryRouterError(
            _NO_PERIOD, 422,
            error_type=MEASURE_UNDEFINED_AT_GRAIN, measures=(_PRIOR,),
        )
    if '"region"' in sql:
        return {
            "columns": ["region", "Amount"],
            "rows": [{"region": "N", "Amount": 60.0}, {"region": "S", "Amount": 40.0}],
        }
    return {"columns": ["Amount"], "rows": [{"Amount": 100.0}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", [
    # the measure beside an ordinary one, nothing else on the report
    f"SELECT {{[Measures].[Amount], [Measures].[{_PRIOR}]}} ON 0 FROM [m]",
    # a field on Rows and no date
    f"SELECT {{[Measures].[Amount], [Measures].[{_PRIOR}]}} ON 0, "
    "NON EMPTY {[region].[region].Members} ON 1 FROM [m]",
    # the only measure
    f"SELECT {{[Measures].[{_PRIOR}]}} ON 0 FROM [m]",
    # the only measure, as Excel writes a single measure: in the slicer
    f"SELECT NON EMPTY {{[region].[region].Members}} ON 0 FROM [m] "
    f"WHERE ([Measures].[{_PRIOR}])",
    # beside a calculated measure that reads it: the placed measure decides
    f"WITH MEMBER [Measures].[Above] AS [Measures].[Amount] - [Measures].[{_PRIOR}] "
    f"SELECT {{[Measures].[Above], [Measures].[{_PRIOR}]}} ON 0 FROM [m]",
])
async def test_a_time_comparison_measure_placed_on_a_report_without_a_date_fails_it(
    monkeypatch, statement,
):
    """The whole statement fails, with a message that names the measure (as
    the field list shows it) and says a date field is needed. No cell is
    returned, and the statement is not asked again without the measure."""
    body, sent = await _run(
        monkeypatch, [], answer=_no_period_router, statement=statement,
    )
    assert _fault_text(body) == _REASON, body
    assert "<CellData>" not in body
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_the_message_is_the_routers_when_the_caption_is_the_name(monkeypatch):
    """Nothing is put in front of the router's sentence when the field list
    shows the measure under the name the sentence already uses."""
    reason = _NO_PERIOD.replace(_PRIOR, "Amount")

    def answer(sql: str) -> dict:
        raise QueryRouterError(
            reason, 422, error_type=MEASURE_UNDEFINED_AT_GRAIN, measures=("Amount",),
        )

    body, _sent = await _run(
        monkeypatch, [], answer=answer,
        statement="SELECT {[Measures].[Amount]} ON 0 FROM [m]",
    )
    assert _fault_text(body) == reason


@pytest.mark.asyncio
async def test_calculated_measure_over_a_measure_with_no_period_says_why(
    monkeypatch,
):
    """A calculated measure that reads a measure with no period reports that
    measure's reason in its cells; it does not show a number worked out from
    a missing operand. The statement succeeds, which is what Excel needs from
    the probe it sends after CREATE SESSION MEMBER (with and without CELL
    PROPERTIES), so the measure can be created before a date is on the
    report."""
    for cell_properties in (" CELL PROPERTIES CELL_ORDINAL", ""):
        body, _sent = await _run(
            monkeypatch, [],
            statement=(
                f"WITH MEMBER [Measures].[Above] AS [Measures].[Amount] - "
                f"[Measures].[{_PRIOR}] SELECT {{[Measures].[Above]}} ON 0 FROM [m]"
                + cell_properties
            ),
        )
        assert "Fault" not in body, body
        assert _axis0(body) == ["[Measures].[Above]"]
        assert _cell_errors(body) == {0: ("2147500037", _REASON)}


@pytest.mark.asyncio
async def test_calculated_measure_on_rows_without_a_date_keeps_the_other_measure(
    monkeypatch,
):
    """A field on Rows, an ordinary measure and a calculated measure over a
    period figure, no date: the ordinary measure keeps its values, each cell
    of the calculated measure carries the reason, and NON EMPTY keeps the
    rows."""
    body, _sent = await _run(
        monkeypatch, [], answer=_no_period_router,
        statement=(
            f"WITH MEMBER [Measures].[Above] AS [Measures].[Amount] - "
            f"[Measures].[{_PRIOR}] "
            "SELECT {[Measures].[Amount], [Measures].[Above]} ON 0, "
            "NON EMPTY {[region].[region].Members} ON 1 FROM [m]"
        ),
    )
    assert "Fault" not in body, body
    axis1 = re.search(r'<Axis name="Axis1">(.*?)</Axis>', body, re.DOTALL).group(1)
    assert len(re.findall(r"<UName>", axis1)) == 2
    assert _cell_errors(body) == {
        1: ("2147500037", _REASON), 3: ("2147500037", _REASON),
    }
    assert re.search(r'<Cell CellOrdinal="2"><Value xsi:type="xsd:double">40.0<', body)


@pytest.mark.asyncio
async def test_a_statement_the_gateway_wrote_itself_is_not_failed(monkeypatch):
    """A statement this gateway writes to evaluate part of a client statement
    (a slicer's "has data" set) reads its measures as operands. One with no
    period is a cell without a value there; it never fails the client's
    statement."""
    sent: list[str] = []
    body, sent = await _run(
        monkeypatch, [], answer=_no_period_router, nested=True,
        statement=(
            f"SELECT {{[Measures].[Amount], [Measures].[{_PRIOR}]}} ON 0, "
            "NON EMPTY {[region].[region].Members} ON 1 FROM [m]"
        ),
    )
    assert "Fault" not in body, body
    assert _cell_errors(body) == {
        1: ("2147500037", _REASON), 3: ("2147500037", _REASON),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("error, text", [
    (QueryRouterError("Access to column 'amount' is restricted.", 403),
     "Access to column 'amount' is restricted."),
    (QueryRouterError(_NO_PERIOD, 422), _NO_PERIOD),
])
async def test_a_refusal_of_the_statement_itself_is_still_the_answer(
    monkeypatch, error, text,
):
    def answer(sql: str) -> dict:
        raise error

    body, sent = await _run(
        monkeypatch, [], answer=answer,
        statement=f"SELECT {{[Measures].[Amount], [Measures].[{_PRIOR}]}} ON 0 FROM [m]",
    )
    assert "Fault" in body and text.replace("'", "&apos;") in body.replace("'", "&apos;")
    assert "<CellData>" not in body and len(sent) == 1


@pytest.mark.asyncio
async def test_ranking_by_a_measure_with_no_value_here_says_why(monkeypatch):
    body, _sent = await _run(
        monkeypatch, [],
        statement=(
            "SELECT {[Measures].[Amount]} ON 0, "
            f"TopCount({{[region].[region].Members}}, 2, [Measures].[{_PRIOR}]) ON 1 "
            "FROM [m]"
        ),
    )
    assert "has no value without a period of its date in the report" in body
    assert "<CellData>" not in body


def _axis0(body: str) -> list[str]:
    axis = re.search(r'<Axis name="Axis0">(.*?)</Axis>', body, re.DOTALL)
    return re.findall(r"<UName>(.*?)</UName>", axis.group(1))


# ---------------------------------------------------------------------------
# A time comparison shown above the level it compares by: empty cells.
#
# The report holds a period, so the measure is not refused. The router says
# which situation it is with ``cause``; nothing here reads the message.
# ---------------------------------------------------------------------------

_ABOVE_LEVEL = (
    f"Time-comparison measure '{_PRIOR}' compares by quarter, and the "
    "hierarchy 'Cal' has no quarter level at or above the level shown, so it "
    "has no value at this level of detail."
)


def _compares_by_quarter(sql: str) -> dict:
    """A router for which the figure has a value only where a quarter is
    shown: above it the typed cause is "no comparison level", and with no
    period at all it is "no period on the report"."""
    if f'"{_PRIOR}"' in sql and '"quarter"' not in sql:
        if '"year"' in sql:
            raise QueryRouterError(
                _ABOVE_LEVEL, 422, error_type=MEASURE_UNDEFINED_AT_GRAIN,
                measures=(_PRIOR,), cause="no_comparison_level",
            )
        raise QueryRouterError(
            _NO_PERIOD, 422, error_type=MEASURE_UNDEFINED_AT_GRAIN,
            measures=(_PRIOR,), cause="no_period_on_report",
        )
    if '"region"' in sql and '"year"' not in sql:
        return _no_period_router(sql)
    return _rows_for(sql)


_YEARS_ONLY = "NON EMPTY {[year].[year].Members} ON 1 FROM [m]"


def _year_of(member_unique_name: str) -> int:
    hier, level, grammar, path = parse_member_uname(member_unique_name)
    assert grammar == "key"
    assert level == "year" or (hier == "[Time].[year]" and level is None)
    assert len(path) == 1
    assert type(path[0]) is int
    return path[0]


@pytest.mark.asyncio
async def test_a_time_comparison_above_its_level_is_shown_with_empty_cells(
    monkeypatch,
):
    body, sent = await _run(
        monkeypatch, [], answer=_compares_by_quarter,
        statement=(
            f"SELECT {{[Measures].[Amount], [Measures].[{_PRIOR}]}} ON 0, "
            + _YEARS_ONLY
        ),
    )
    assert "Fault" not in body, body
    assert _cell_errors(body) == {}
    grid = _grid(body)
    assert {
        (_year_of(row), measure): value for (row, measure), value in grid.items()
    } == {
        (2024, "Amount"): 30.0, (2024, _PRIOR): None,
        (2025, "Amount"): 70.0, (2025, _PRIOR): None,
    }
    # Asked once with the figure, once without it.
    assert len(sent) == 2 and f'"{_PRIOR}"' not in sent[1]


@pytest.mark.asyncio
async def test_the_only_measure_above_its_level_leaves_an_empty_report_not_a_fault(
    monkeypatch,
):
    body, _sent = await _run(
        monkeypatch, [], answer=_compares_by_quarter,
        statement=(
            f"SELECT {{[Measures].[{_PRIOR}]}} ON 0, "
            "{[year].[year].Members} ON 1 FROM [m]"
        ),
    )
    assert "Fault" not in body, body
    assert _cell_errors(body) == {}
    assert all(value is None for value in _grid(body).values())


@pytest.mark.asyncio
async def test_opened_to_the_comparison_level_the_rows_have_numbers_and_the_totals_are_empty(
    monkeypatch,
):
    body, _sent = await _run(
        monkeypatch, ["Amount", _PRIOR], answer=_compares_by_quarter,
    )
    assert "Fault" not in body, body
    grid = _grid(body)
    # Quarter rows: the figure has its value.
    assert grid[(_row(grid, "quarter", (2025, 1)), _PRIOR)] == 10.0
    assert grid[(_row(grid, "quarter", (2025, 2)), _PRIOR)] == 20.0
    # Year subtotal rows and the Grand Total: above the level, empty; the
    # ordinary measure keeps its totals.
    for level, path, amount in (
        ("year", (2024,), 30.0), ("year", (2025,), 70.0), ("All", (), 100.0),
    ):
        assert grid[(_row(grid, level, path), _PRIOR)] is None
        assert grid[(_row(grid, level, path), "Amount")] == amount


@pytest.mark.asyncio
async def test_a_calculated_measure_reads_the_empty_cell_as_an_empty_operand(
    monkeypatch,
):
    """No cell error: the operand is an empty cell, so the client-written
    formula follows the empty-value rule (one empty operand counts as zero)."""
    body, _sent = await _run(
        monkeypatch, [], answer=_compares_by_quarter,
        statement=(
            f"WITH MEMBER [Measures].[Above] AS [Measures].[Amount] - "
            f"[Measures].[{_PRIOR}] "
            "SELECT {[Measures].[Amount], [Measures].[Above]} ON 0, "
            + _YEARS_ONLY
        ),
    )
    assert "Fault" not in body, body
    assert _cell_errors(body) == {}
    grid = _grid(body)
    assert {
        _year_of(row): grid[(row, "Above")] for row, _m in grid
    } == {2024: 30.0, 2025: 70.0}


@pytest.mark.asyncio
async def test_no_period_at_all_still_fails_the_report_when_the_cause_is_stated(
    monkeypatch,
):
    body, sent = await _run(
        monkeypatch, [], answer=_compares_by_quarter,
        statement=(
            f"SELECT {{[Measures].[Amount], [Measures].[{_PRIOR}]}} ON 0, "
            "NON EMPTY {[region].[region].Members} ON 1 FROM [m]"
        ),
    )
    assert _fault_text(body) == _REASON, body
    assert "<CellData>" not in body and len(sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("rows_set", [
    f"TopCount({{[year].[year].Members}}, 1, [Measures].[{_PRIOR}])",
    f"Filter({{[year].[year].Members}}, [Measures].[{_PRIOR}] > 5)",
])
async def test_ranking_or_filtering_by_a_measure_above_its_level_says_why(
    monkeypatch, rows_set,
):
    body, _sent = await _run(
        monkeypatch, [], answer=_compares_by_quarter,
        statement=f"SELECT {{[Measures].[Amount]}} ON 0, {rows_set} ON 1 FROM [m]",
    )
    assert "has no value at the level of detail this report shows" in body, body
    assert "<CellData>" not in body
