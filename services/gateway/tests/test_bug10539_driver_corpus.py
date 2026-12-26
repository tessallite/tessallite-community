"""Bug-10539 L5 — unit gate: every driver-corpus statement runs on the imitation
and returns PostgreSQL's column names and types.

Spec R6. The corpus (``tests/jdbc_driver_corpus/``) holds the verbatim metadata
statements of pgjdbc, Npgsql, psycopg, DBeaver, Power BI (Npgsql 4.0.17),
Metabase, Jaspersoft Studio and psql. ``expected_shapes.json`` records what a
real PostgreSQL 15 returns for each (``scripts/capture_jdbc_corpus_shapes.py``);
the differential gate (``tests/integration/test_bug10539_catalogue_differential.py``)
re-checks it live, with row counts.

Execution scope: isolated (in-memory SQLite). Tier: T2.
"""
from __future__ import annotations

import json

import pytest

from jdbc_driver_corpus import (
    EXPECTED_SHAPES, bind, imitation_oid_resolver, load_corpus, surface_catalogue,
)
from src.jdbc.server import _substitute_params

CORPUS = load_corpus()
EXPECTED = json.loads(EXPECTED_SHAPES.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def catalogue():
    cat = surface_catalogue("jcf_corpus")
    yield cat
    cat.close()


def test_corpus_covers_the_clients_and_methods_of_the_spec():
    clients = {s.client for s in CORPUS}
    assert {
        "pgjdbc-42.7.8", "pgjdbc-42.5.1", "npgsql-8.0.5", "npgsql-4.0.17-powerbi",
        "psycopg-3.2.3", "dbeaver-24.2.0", "metabase-0.50.0", "jaspersoft-studio", "psql-15",
    } <= clients
    pgjdbc = {s.name.split("(")[0] for s in CORPUS if s.client == "pgjdbc-42.7.8"}
    assert {
        "getSchemas", "getCatalogs", "getTables", "getColumns", "getPrimaryKeys",
        "getImportedKeys", "getExportedKeys", "getIndexInfo", "getTypeInfo", "getProcedures",
        "getFunctions", "getUDTs", "getMaxIndexKeys", "getTablePrivileges", "getColumnPrivileges",
    } <= pgjdbc


def test_expected_shapes_are_recorded_for_every_statement():
    assert set(EXPECTED) == {s.key for s in CORPUS}


@pytest.mark.parametrize("statement", CORPUS, ids=[s.key for s in CORPUS])
def test_statement_runs_with_postgresql_names_and_types(catalogue, statement):
    sql = bind(statement, _substitute_params, imitation_oid_resolver(catalogue))
    result = catalogue.execute(sql)
    assert result is not None, "not routed to the catalogue"
    columns, _rows = result
    assert [list(c) for c in columns] == EXPECTED[statement.key]
