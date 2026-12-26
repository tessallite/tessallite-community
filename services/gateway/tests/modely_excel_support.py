"""Shared driver for tests that replay real-Excel MDX against the modely shape.

Uses the deployed modely catalogue fixture (``fixtures/lane15_modely_shape.json``)
and a caller-supplied stand-in for the query router, so a test sends the exact
statement Excel sent and reads the parsed MDDataSet the gateway returns.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import sqlglot
from defusedxml import ElementTree as ET
from sqlglot import exp

from src.dax import xmla_server
from src.dax.member_uname import canonical_member_uname
from src.dax.subtotal_engine import GROUPING_MARKER_PREFIX

CATALOG = "acme-demo__project1__modely"
MD = "urn:schemas-microsoft-com:xml-analysis:mddataset"
ROWSET = "urn:schemas-microsoft-com:xml-analysis:rowset"
XSI = "http://www.w3.org/2001/XMLSchema-instance"
_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_XMLA = "urn:schemas-microsoft-com:xml-analysis"

_FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures/lane15_modely_shape.json").read_text()
)


def modely_measures() -> list[dict[str, Any]]:
    return [dict(m, default_agg=m.get("default_agg") or "sum") for m in _FIXTURE["measures"]]


def modely_dimensions() -> list[dict[str, Any]]:
    return [dict(d) for d in _FIXTURE["dimensions"]]


def modely_hierarchies() -> list[dict[str, Any]]:
    return [json.loads(json.dumps(h)) for h in _FIXTURE["hierarchies"] if h.get("levels")]


_AFFINITY = {int: "INTEGER", float: "REAL", bool: "INTEGER"}


class FactRouter:
    """Stand-in for the query router backed by an in-memory fact table.

    Runs the SQL the gateway generated against SQLite, so the answer follows
    the statement's own GROUP BY / WHERE rather than a canned result. A
    ``grouping_sets`` request is served as one result with the grouping
    markers the real router projects. Every SQL text is recorded in ``sql``.
    """

    def __init__(self, rows: list[dict[str, Any]], table: str = "modely") -> None:
        self.sql: list[str] = []
        self.measure_aggregations = {"base_amount": "sum"}
        self.columns = list(rows[0])
        self._db = sqlite3.connect(":memory:")
        # Declared affinities let SQLite compare a number column with the
        # quoted literal the gateway writes, as PostgreSQL does.
        quoted = ", ".join(
            f'"{c}" {_AFFINITY.get(type(rows[0][c]), "TEXT")}' for c in self.columns
        )
        self._db.execute(f'CREATE TABLE "{table}" ({quoted})')
        self._db.executemany(
            f'INSERT INTO "{table}" VALUES ({", ".join("?" for _ in self.columns)})',
            [tuple(r[c] for c in self.columns) for r in rows],
        )

    def _run(self, sql: str) -> dict[str, Any]:
        # The governed router resolves aggregate output aliases in ORDER BY.
        # SQLite instead reads the ungrouped source column inside COALESCE,
        # even when SELECT aliases SUM(column) with that same name. Resolve
        # the fixture's output references before asking SQLite to execute it.
        tree = sqlglot.parse_one(sql, read="postgres")
        order = tree.args.get("order")
        if order is not None:
            aggregates = {item.alias: item.this for item in tree.expressions
                          if isinstance(item, exp.Alias) and item.this.find(exp.AggFunc)}
            for column in list(order.find_all(exp.Column)):
                # Inside an aggregate the name is the input column already.
                if (not column.table and column.name in aggregates
                        and column.find_ancestor(exp.AggFunc) is None):
                    column.replace(aggregates[column.name].copy())
            sql = tree.sql(dialect="sqlite")
        cursor = self._db.execute(sql)
        names = [d[0] for d in cursor.description]
        return {"columns": names,
                "rows": [dict(zip(names, row)) for row in cursor.fetchall()],
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7,
                "truncated": False}

    async def __call__(self, *, sql, grouping_sets=None, **_kw) -> dict[str, Any]:
        self.sql.append(sql)
        if not grouping_sets:
            if "GROUP BY" in sql:
                # A bare measure of a grouped query is its own aggregate.
                tree = sqlglot.parse_one(sql, read="postgres")
                if "GROUP BY ()" in sql:
                    tree.set("group", None)
                tree.set("expressions", [
                    exp.alias_(
                        exp.Count(this=exp.Distinct(expressions=[item.copy()]))
                        if self.measure_aggregations[item.name] == "count_distinct"
                        else exp.func(self.measure_aggregations[item.name], item.copy()),
                        item.name, quoted=True,
                    )
                    if isinstance(item, exp.Column) and item.name in self.measure_aggregations else item
                    for item in tree.expressions
                ])
                sql = tree.sql(dialect="sqlite")
            answer = self._run(sql)
            if "ORDER BY" not in sql:
                # SQLite groups by sorting; a real source promises no order.
                answer["rows"].reverse()
            return answer
        tree = sqlglot.parse_one(sql, read="postgres")
        union = [e.name for e in tree.args["group"].expressions]
        measures = [e for e in tree.expressions if e.alias_or_name not in union]
        columns = (union + [f"{GROUPING_MARKER_PREFIX}{d}" for d in union]
                   + [m.alias_or_name for m in measures])
        out: list[dict[str, Any]] = []
        for grain in grouping_sets:
            query = tree.copy()
            query.set("order", None)
            query.set("expressions", [
                e.copy() for e in tree.expressions
                if e.alias_or_name in grain or e.alias_or_name not in union
            ])
            query.set("group", exp.Group(
                expressions=[exp.column(d, quoted=True) for d in grain],
            ) if grain else None)
            for row in self._run(query.sql(dialect="sqlite"))["rows"]:
                merged = {d: row.get(d) if d in grain else None for d in union}
                merged.update({f"{GROUPING_MARKER_PREFIX}{d}": 0 if d in grain else 1
                               for d in union})
                merged.update({m.alias_or_name: row.get(m.alias_or_name)
                               for m in measures})
                out.append(merged)
        return {"columns": columns, "rows": out,
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7,
                "truncated": False}


def install_modely(
    monkeypatch, router: FactRouter, *, measures=None, dimensions=None,
) -> None:
    router.measure_aggregations = {measure["name"]: measure.get("default_agg") or "sum"
                                   for measure in (measures if measures is not None else modely_measures())}

    async def resolve(*_a, **_k):
        return "model-1", "project-1", None, None

    async def get_measures(*_a, **_k):
        return measures if measures is not None else modely_measures()

    async def get_dimensions(*_a, **_k):
        return dimensions if dimensions is not None else modely_dimensions()

    async def get_hierarchies(*_a, **_k):
        return modely_hierarchies()

    async def empty(*_a, **_k):
        return []

    async def slug(*_a, **_k):
        return "modely"

    for name, fn in {
        "_resolve_model_id": resolve, "_resolve_model_slug": slug,
        "get_model_measures": get_measures,
        "get_model_dimensions": get_dimensions,
        "get_model_hierarchies": get_hierarchies,
        "get_model_named_sets": empty, "get_model_kpis": empty,
        "list_all_models_for_tenant": empty, "execute_query": router,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)


def flat_member_name(hierarchy: str, key: Any) -> str:
    """The published unique name for a regular member of a flat attribute."""
    return canonical_member_uname(hierarchy, "", [key], is_multi_level=False)


async def execute(
    statement: str, *, session_id: str = "sid-excel", axis_format: str = "TupleFormat",
) -> str:
    response = await execute_response(statement, session_id=session_id, axis_format=axis_format)
    return response.body.decode("utf-8")


async def execute_response(
    statement: str, *, session_id: str = "sid-excel", axis_format: str = "TupleFormat",
) -> xmla_server.Response:
    envelope = ET.fromstring(
        f'''<soap:Envelope xmlns:soap="{_SOAP}"><soap:Body>
        <Execute xmlns="{_XMLA}">
          <Command><Statement>{escape(statement)}</Statement></Command>
          <Properties><PropertyList><Catalog>{CATALOG}</Catalog>
          <Format>Multidimensional</Format><AxisFormat>{escape(axis_format)}</AxisFormat>
          </PropertyList></Properties>
        </Execute></soap:Body></soap:Envelope>'''
    )
    return await xmla_server._handle_execute(
        xmla_server._find_method(envelope), tenant_slug="acme-demo",
        jwt_token="token", session_id=session_id,
    )


async def discover(request_type: str, restrictions: str, session_id: str) -> list[dict[str, str]]:
    """One Discover as Excel sends it; the rows as {column: text}."""
    envelope = ET.fromstring(
        f'''<soap:Envelope xmlns:soap="{_SOAP}"><soap:Body>
        <Discover xmlns="{_XMLA}">
          <RequestType>{request_type}</RequestType>
          <Restrictions><RestrictionList>{restrictions}</RestrictionList></Restrictions>
          <Properties><PropertyList><Catalog>{CATALOG}</Catalog>
          <SspropInitAppName>Excel</SspropInitAppName></PropertyList></Properties>
        </Discover></soap:Body></soap:Envelope>'''
    )
    response = await xmla_server._handle_discover(
        xmla_server._find_method(envelope), tenant_slug="acme-demo",
        jwt_token="token", endpoint_url="http://127.0.0.1:8080/api/v1/xmla/",
        session_id=session_id,
    )
    row_tag = f"{{{ROWSET}}}"
    root = ET.fromstring(response.body.decode("utf-8"))
    return [
        {child.tag.replace(row_tag, ""): child.text or "" for child in row}
        for row in root.iter(f"{row_tag}row")
    ]


@dataclass
class DataSet:
    """A parsed MDDataSet: axis positions as member lists, cells by ordinal."""

    axes: dict[str, list[list[dict[str, str]]]]
    cells: dict[int, str | None]
    fault: str | None = None

    def unames(self, axis: str) -> list[tuple[str, ...]]:
        return [tuple(m["UName"] for m in pos) for pos in self.axes.get(axis, [])]

    def captions(self, axis: str) -> list[tuple[str, ...]]:
        return [tuple(m["Caption"] for m in pos) for pos in self.axes.get(axis, [])]

    def grid(self) -> list[list[str | None]]:
        ncols = len(self.axes.get("Axis0", [])) or 1
        nrows = len(self.axes.get("Axis1", [])) if "Axis1" in self.axes else 1
        return [[self.cells.get(r * ncols + c) for c in range(ncols)]
                for r in range(nrows)]


def parse_dataset(body: str) -> DataSet:
    envelope = ET.fromstring(body)
    fault = envelope.find(f".//{{{_SOAP}}}Fault")
    if fault is not None:
        text = fault.findtext(f"{{{_SOAP}}}faultstring") or fault.findtext("faultstring")
        return DataSet({}, {}, fault=text or "fault")
    root = envelope.find(f".//{{{MD}}}root")
    assert root is not None, body[:500]
    axes: dict[str, list[list[dict[str, str]]]] = {}
    for axis in root.findall(f"{{{MD}}}Axes/{{{MD}}}Axis"):
        positions: list[list[dict[str, str]]] = []
        for tup in axis.findall(f"{{{MD}}}Tuples/{{{MD}}}Tuple"):
            positions.append([_member(m) for m in tup.findall(f"{{{MD}}}Member")])
        for members in axis.findall(f"{{{MD}}}Members"):
            positions.extend([_member(m)] for m in members.findall(f"{{{MD}}}Member"))
        axes[axis.attrib["name"]] = positions
    cells: dict[int, str | None] = {}
    for cell in root.findall(f"{{{MD}}}CellData/{{{MD}}}Cell"):
        value = cell.find(f"{{{MD}}}Value")
        nil = value is None or value.attrib.get(f"{{{XSI}}}nil") == "true"
        cells[int(cell.attrib["CellOrdinal"])] = None if nil else value.text
    return DataSet(axes, cells)


def _member(element) -> dict[str, str]:
    out = {"Hierarchy": element.attrib.get("Hierarchy", "")}
    for child in element:
        out[child.tag.rsplit("}", 1)[-1]] = child.text or ""
    return out
