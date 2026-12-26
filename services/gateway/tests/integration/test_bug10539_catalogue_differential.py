"""Bug-10539 L5 — differential gate: the driver corpus on a real PostgreSQL 15
and on the gateway imitation give the same result columns, and the same row
counts for object listings.

Spec R6. A scratch database holding the same surface as the imitation's fixture
(project schema ``retail`` with ``sales`` and ``region``, the ``info`` views) is
created on the server and dropped afterwards. Differences are fixed or listed in
``tests/jdbc_driver_corpus/allow_list.json`` with a reason; an allow-list entry
that no longer differs fails the gate, so the list cannot go stale.

Requires a PostgreSQL URL whose role may create a database::

    TESSALLITE_CATALOGUE_DIFF_DB_URL=postgresql://postgres@127.0.0.1:55440/postgres \
      python -m pytest tests/integration/test_bug10539_catalogue_differential.py

(``TESSALLITE_VERSIONING_DB_URL`` / ``SYSTEM_DATABASE_URL`` are used when set.)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from src.jdbc.server import _substitute_params

# the corpus package lives in the unit-test directory (one level up)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jdbc_driver_corpus import (  # noqa: E402
    ALLOW_LIST, ScratchDatabase, bind, imitation_oid_resolver, load_corpus, postgres_answer,
    postgres_oid_resolver, postgres_url_from_env, surface_catalogue,
)
from test_bug10539_catalogue_translation import _LIKE_PATTERN_CASES  # noqa: E402

pytestmark = pytest.mark.asyncio


async def test_corpus_matches_real_postgresql():
    url = postgres_url_from_env()
    if not url:
        pytest.skip("no PostgreSQL URL configured (TESSALLITE_CATALOGUE_DIFF_DB_URL)")
    allow = json.loads(ALLOW_LIST.read_text(encoding="utf-8"))
    differences: dict[str, dict[str, str]] = {}
    async with ScratchDatabase(url) as (conn, database):
        catalogue = surface_catalogue(database)
        pg_oid = await postgres_oid_resolver(conn)
        im_oid = imitation_oid_resolver(catalogue)
        for statement in load_corpus():
            pg_columns, pg_count = await postgres_answer(conn, bind(statement, _substitute_params, pg_oid))
            result = catalogue.execute(bind(statement, _substitute_params, im_oid))
            assert result is not None, f"{statement.key}: not routed to the catalogue"
            im_columns, im_rows = result
            found = {}
            if [tuple(c) for c in pg_columns] != [tuple(c) for c in im_columns]:
                found["shape"] = f"PostgreSQL {pg_columns} / imitation {im_columns}"
            if statement.listing and pg_count != len(im_rows):
                found["rows"] = f"PostgreSQL {pg_count} rows / imitation {len(im_rows)}"
            if found:
                differences[statement.key] = found
        catalogue.close()
    unexplained = {
        key: {kind: text for kind, text in found.items() if kind not in allow.get(key, {})}
        for key, found in differences.items()
    }
    unexplained = {key: found for key, found in unexplained.items() if found}
    stale = {
        key: kinds for key, kinds in allow.items()
        if any(kind not in differences.get(key, {}) for kind in kinds)
    }
    assert not unexplained, json.dumps(unexplained, indent=1)
    assert not stale, f"allow-list entries that no longer differ: {sorted(stale)}"


async def test_metadata_like_patterns_match_real_postgresql():
    # Bug-11054: exercise PostgreSQL's real default/explicit escape semantics.
    url = postgres_url_from_env()
    if not url:
        pytest.skip("no PostgreSQL URL configured (TESSALLITE_CATALOGUE_DIFF_DB_URL)")
    async with ScratchDatabase(url) as (conn, database):
        catalogue = surface_catalogue(database)
        try:
            for predicate, answer in _LIKE_PATTERN_CASES:
                sql = f"SELECT {predicate} AS matches"
                statement = await conn.prepare(sql)
                native = await statement.fetchval()
                assert native is (answer == "t"), predicate
                columns, rows = catalogue.evaluate_constant_select(sql)
                assert columns == [(field.name, field.type.oid)
                                   for field in statement.get_attributes()]
                assert rows == [["t" if native else "f"]], predicate
        finally:
            catalogue.close()
