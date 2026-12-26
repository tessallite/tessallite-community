#!/usr/bin/env python3
"""Record PostgreSQL's result shape for every corpus statement (Bug-10539).

Runs each statement of ``tests/jdbc_driver_corpus`` against a real PostgreSQL 15
holding the corpus surface (a scratch database, dropped afterwards) and writes
``tests/jdbc_driver_corpus/expected_shapes.json``: the column names and type
OIDs PostgreSQL returns. The unit gate compares the imitation with this file.

Usage (from ``tessallite/services/gateway``)::

    TESSALLITE_CATALOGUE_DIFF_DB_URL=postgresql://postgres@127.0.0.1:55440/postgres \
        python scripts/capture_jdbc_corpus_shapes.py

The password comes from ``PGPASSWORD`` or ``~/.pgpass``.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT.parents[1])]

from jdbc_driver_corpus import (  # noqa: E402
    EXPECTED_SHAPES, ScratchDatabase, bind, load_corpus, postgres_answer, postgres_oid_resolver,
    postgres_url_from_env,
)
from src.jdbc.server import _substitute_params  # noqa: E402


async def main() -> int:
    url = postgres_url_from_env()
    if not url:
        print("set TESSALLITE_CATALOGUE_DIFF_DB_URL", file=sys.stderr)
        return 2
    shapes: dict[str, list] = {}
    failures = []
    async with ScratchDatabase(url) as (conn, _name):
        resolve = await postgres_oid_resolver(conn)
        for statement in load_corpus():
            sql = bind(statement, _substitute_params, resolve)
            try:
                columns, _count = await postgres_answer(conn, sql)
            except Exception as exc:  # a corpus statement PostgreSQL itself rejects
                failures.append(f"{statement.key}: {exc}")
                continue
            shapes[statement.key] = [[name, oid] for name, oid in columns]
    EXPECTED_SHAPES.write_text(json.dumps(shapes, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {EXPECTED_SHAPES}: {len(shapes)} statements")
    for failure in failures:
        print("PostgreSQL rejected", failure, file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
