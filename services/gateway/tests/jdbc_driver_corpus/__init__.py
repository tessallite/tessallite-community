"""JDBC / BI-client metadata statement corpus (Bug-10539, spec R6).

One ``.sql`` file per client and version. Each statement is the verbatim text
the client sends, taken from the driver or tool source or from gateway logs
(each entry names its source). Format::

    -- @name <method or action, with its arguments>
    -- @source <where the text comes from>
    -- @params ["retail", "%"]          (optional: values bound to $1, $2 ...)
    -- @param_oids [1043, 1043]         (optional: their declared type OIDs)
    -- @listing                         (optional: compare row counts too)
    -- @oid_param 1 regclass retail.sales   (optional, repeatable: $1 is that object's
                                            OID, which differs between the two sides)
    <statement text>
    -- @end

Parameters are substituted by the gateway's own ``_substitute_params`` (the
path a Bind takes), so the catalogue sees what it sees in production.

Coverage notes: Tableau's PostgreSQL connector runs on pgjdbc, so its driver
metadata calls are the pgjdbc file's; Tableau's own statements, Power BI's
navigation statements (its driver layer is Npgsql 4.0.17) and Metabase's
HoneySQL-built table listing are not public text and are left to live
verification. Npgsql 6+ sends its type-loading statements as one
multi-statement Query, which the gateway refuses (Bug-7591); each statement is
covered here on its own.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

CORPUS_DIR = Path(__file__).resolve().parent
EXPECTED_SHAPES = CORPUS_DIR / "expected_shapes.json"
ALLOW_LIST = CORPUS_DIR / "allow_list.json"


@dataclass(frozen=True)
class CorpusStatement:
    client: str
    name: str
    source: str
    sql: str
    params: tuple = ()
    param_oids: tuple = ()
    listing: bool = False
    oid_params: tuple = ()          # ((index, reg kind, object name), ...)
    key: str = field(default="")


def load_corpus() -> list[CorpusStatement]:
    statements: list[CorpusStatement] = []
    for path in sorted(CORPUS_DIR.glob("*.sql")):
        client = path.stem
        header: dict[str, str] = {}
        oid_params: list[tuple] = []
        body: list[str] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("-- @end"):
                name = header["name"]
                statements.append(CorpusStatement(
                    client=client,
                    name=name,
                    source=header.get("source", ""),
                    sql="\n".join(body).strip(),
                    params=tuple(json.loads(header.get("params", "[]"))),
                    param_oids=tuple(json.loads(header.get("param_oids", "[]"))),
                    listing="listing" in header,
                    oid_params=tuple(oid_params),
                    key=f"{client} :: {name}",
                ))
                header, oid_params, body = {}, [], []
            elif line.startswith("-- @") and not body:
                tag, _, value = line[4:].partition(" ")
                if tag == "oid_param":
                    index, kind, obj = (value.split() + ["regclass", "retail.sales"])[:3]
                    oid_params.append((int(index), kind, obj))
                header[tag] = value.strip()
            elif header:
                body.append(line)
    keys = [s.key for s in statements]
    duplicates = {k for k in keys if keys.count(k) > 1}
    if duplicates:
        raise ValueError(f"duplicate corpus entries: {sorted(duplicates)}")
    return statements


def bind(statement: CorpusStatement, substitute, resolve_oid=None) -> str:
    """The statement text after the gateway's parameter substitution.

    *resolve_oid(kind, name)* gives this side's OID of an object named by an
    ``@oid_param`` (``'retail.sales'::regclass`` differs between PostgreSQL
    and the imitation); it is written as the digits the client sends.
    """
    sql = statement.sql
    for index, kind, name in statement.oid_params:
        sql = sql.replace(f"${index}", str(int(resolve_oid(kind, name))))
    if not statement.params:
        return sql
    return substitute(sql, list(statement.params), list(statement.param_oids) or None)


def imitation_oid_resolver(catalogue):
    return lambda kind, name: catalogue._reg_in(kind)(name)


async def postgres_oid_resolver(conn):
    cache = {}
    for statement in load_corpus():
        for _index, kind, name in statement.oid_params:
            if (kind, name) not in cache:
                cache[(kind, name)] = await conn.fetchval(f"SELECT $1::{kind}::oid", name)
    return lambda kind, name: cache[(kind, name)]


# The equivalent schema of the test model surface: project schema ``retail``
# with two relations (the imitation's fixture below lists the same surface).
SURFACE_TABLES = {
    "sales": [
        {"name": "order_id", "data_type": "bigint", "is_primary_key": True, "description": "Order number"},
        {"name": "region_code", "data_type": "text"},
        {"name": "amount", "data_type": "numeric(18,2)", "kind": "measure"},
        {"name": "order_date", "data_type": "date"},
    ],
    "region": [
        {"name": "region_code", "data_type": "text", "is_primary_key": True},
        {"name": "region_name", "data_type": "varchar"},
    ],
}
SURFACE_FOREIGN_KEYS = {"sales": [{
    "column_name": "region_code", "foreign_table_name": "region",
    "foreign_column_name": "region_code",
}]}
SURFACE_DESCRIPTIONS = {"sales": "Sales facts"}

# The same surface as PostgreSQL DDL (the differential gate's scratch database).
SURFACE_DDL = [
    "CREATE SCHEMA retail",
    "CREATE TABLE retail.region (region_code text PRIMARY KEY, region_name varchar)",
    "CREATE TABLE retail.sales (order_id bigint PRIMARY KEY, "
    "region_code text REFERENCES retail.region(region_code), amount numeric(18,2), order_date date)",
    "ALTER TABLE retail.sales RENAME CONSTRAINT sales_region_code_fkey TO sales_fkey_1",
    "COMMENT ON TABLE retail.sales IS 'Sales facts'",
    "COMMENT ON COLUMN retail.sales.order_id IS 'Order number'",
    "CREATE SCHEMA info",
    "CREATE VIEW info.model_freshness AS SELECT NULL::text AS model_name, NULL::text AS measure_name, "
    "NULL::text AS last_refreshed_at, NULL::text AS source_system WHERE false",
    "CREATE VIEW info.model_lineage AS SELECT NULL::text AS model_name, NULL::text AS object_type, "
    "NULL::text AS object_name, NULL::text AS source_table, NULL::text AS source_column WHERE false",
    "CREATE VIEW info.model_owners AS SELECT NULL::text AS model_name, NULL::text AS owner_user_email, "
    "NULL::text AS owner_team WHERE false",
]


def surface_catalogue(tenant_slug: str):
    """The gateway imitation over the corpus surface."""
    from src.jdbc.catalogue import CatalogueDB

    return CatalogueDB(
        model_names=list(SURFACE_TABLES),
        table_columns=SURFACE_TABLES,
        table_descriptions=SURFACE_DESCRIPTIONS,
        table_foreign_keys=SURFACE_FOREIGN_KEYS,
        tenant_slug=tenant_slug,
        table_project_slug={name: "retail" for name in SURFACE_TABLES},
    )


# ---------------------------------------------------------------------------
# Real PostgreSQL side (differential gate and expected-shape capture)
# ---------------------------------------------------------------------------

def postgres_url_from_env() -> str | None:
    """A PostgreSQL URL whose role may create a scratch database."""
    import os

    url = (
        os.environ.get("TESSALLITE_CATALOGUE_DIFF_DB_URL")
        or os.environ.get("TESSALLITE_VERSIONING_DB_URL")
        or os.environ.get("SYSTEM_DATABASE_URL")
    )
    return url.replace("postgresql+asyncpg://", "postgresql://") if url else None


class ScratchDatabase:
    """``async with ScratchDatabase(url) as (conn, name)``: a dedicated database
    holding the corpus surface, dropped afterwards."""

    def __init__(self, url: str) -> None:
        self._url = url
        self._admin = None
        self.name = None

    async def __aenter__(self):
        import uuid

        import asyncpg

        self._admin = await asyncpg.connect(self._url)
        self.name = f"jcf_corpus_{uuid.uuid4().hex[:12]}"
        # Bug-10876: a real server has roles of its own besides the session
        # user; the allow-list records that difference for psql's \du. A fresh
        # CI server has only its bootstrap role unless an earlier job created
        # others, so the comparison passed or failed with the job order. The
        # scratch server state now always includes one role of its own.
        self.role = f"jcf_role_{uuid.uuid4().hex[:12]}"
        await self._admin.execute(f'CREATE ROLE "{self.role}" NOLOGIN')
        await self._admin.execute(f'CREATE DATABASE "{self.name}"')
        base, _, _db = self._url.rpartition("/")
        query = ""
        if "?" in _db:
            query = "?" + _db.split("?", 1)[1]
        self.conn = await asyncpg.connect(f"{base}/{self.name}{query}")
        for statement in SURFACE_DDL:
            await self.conn.execute(statement)
        await self.conn.execute("SET TIME ZONE 'UTC'")
        # pg_attribute.attmissingval is anyarray, which asyncpg cannot decode
        await self.conn.set_type_codec(
            "anyarray", schema="pg_catalog", encoder=str, decoder=str, format="text",
        )
        return self.conn, self.name

    async def __aexit__(self, *exc):
        try:
            await self.conn.close()
        finally:
            await self._admin.execute(f'DROP DATABASE IF EXISTS "{self.name}"')
            await self._admin.execute(f'DROP ROLE IF EXISTS "{self.role}"')
            await self._admin.close()


async def postgres_answer(conn, sql: str) -> tuple[list[tuple[str, int]], int]:
    """(column names and type OIDs, row count) of *sql* on a real PostgreSQL."""
    statement = await conn.prepare(sql)
    columns = [(attribute.name, attribute.type.oid) for attribute in statement.get_attributes()]
    rows = await statement.fetch()
    return columns, len(rows)
