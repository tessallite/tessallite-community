"""PostgreSQL catalogue evidence for transferring text comparison."""
from dataclasses import dataclass
from typing import Any, Mapping


# Read both names used for the locale across supported PostgreSQL releases.
# A database's default pseudo-collation takes its definition from pg_database.
COLLATION_DEFINITION = """
    ns.nspname AS collation_schema, co.collname AS collation_name,
    CAST(CASE WHEN co.collprovider = 'd' THEN db.datlocprovider ELSE co.collprovider END AS text) AS provider,
    CASE WHEN co.collprovider = 'd' THEN db.datcollate ELSE co.collcollate END AS lc_collate,
    CASE WHEN co.collprovider = 'd' THEN db.datctype ELSE co.collctype END AS lc_ctype,
    CASE WHEN co.collprovider = 'd'
        THEN COALESCE(to_jsonb(db)->>'datlocale', to_jsonb(db)->>'daticulocale')
        ELSE COALESCE(to_jsonb(co)->>'colllocale', to_jsonb(co)->>'colliculocale')
    END AS locale,
    CASE WHEN co.collprovider = 'd' THEN to_jsonb(db)->>'daticurules'
        ELSE to_jsonb(co)->>'collicurules'
    END AS rules,
    co.collisdeterministic AS deterministic,
    CASE WHEN co.collprovider = 'd' THEN db.datcollversion ELSE co.collversion END AS version,
    CASE WHEN co.collprovider = 'd' THEN pg_catalog.pg_database_collation_actual_version(db.oid)
        ELSE pg_catalog.pg_collation_actual_version(co.oid)
    END AS actual_version,
    pg_catalog.pg_encoding_to_char(db.encoding) AS encoding
"""
COLLATION_CATALOGUE = """
    JOIN pg_catalog.pg_namespace ns ON ns.oid = co.collnamespace
    JOIN pg_catalog.pg_database db ON db.datname = pg_catalog.current_database()
"""
COLUMN_COLLATION_CATALOGUE = f"""
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
    JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation
    {COLLATION_CATALOGUE}
"""


@dataclass(frozen=True, slots=True)
class PostgresCollation:
    name: tuple[str, str]
    definition: tuple[str | bool | None, ...]

    @classmethod
    def from_catalogue(cls, row: Mapping[str, Any]) -> "PostgresCollation | None":
        provider = row["provider"]
        version = row["actual_version"]
        if version != row["version"]:
            return None
        if (
            provider == "c" and row["lc_collate"] in {"C", "POSIX"}
            or provider == "b" and row["locale"] in {"C", "C.UTF-8", "PG_UNICODE_FAST"}
        ):
            # PostgreSQL's built-in locales and libc C/POSIX use byte order
            # and exact equality. Case conversion is not part of key comparison.
            provider, version = "c", None
            comparison = ("C", None)
        elif provider == "i" and row["locale"] and version:
            comparison = (row["locale"], row["rules"])
        elif provider == "c" and row["lc_collate"] and version:
            comparison = (row["lc_collate"], row["lc_ctype"])
        else:
            return None
        return cls(
            (row["collation_schema"], row["collation_name"]),
            (provider, *comparison, row["deterministic"], version, row["encoding"]),
        )


RUNTIME_COLLATIONS = f"""
    SELECT {COLLATION_DEFINITION}
    FROM pg_catalog.pg_collation co
    {COLLATION_CATALOGUE}
    WHERE co.collencoding IN (-1, db.encoding) AND pg_catalog.has_schema_privilege(ns.oid, 'USAGE')
    ORDER BY (co.collprovider = 'd') DESC, ns.nspname, co.collname
"""
