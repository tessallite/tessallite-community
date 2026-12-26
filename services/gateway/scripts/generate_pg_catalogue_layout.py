#!/usr/bin/env python3
"""Generate the PostgreSQL catalogue layout the JDBC gateway imitates (Bug-10539).

Reads a real PostgreSQL 15 server READ-ONLY and writes
``src/jdbc/pg_catalogue_layout.json``:

* every ``pg_catalog`` and ``information_schema`` relation (tables and views)
  with every column: name, PostgreSQL type, ordinal and the type OID a
  RowDescription carries for it (a domain goes on the wire as its base type);
* the full ``pg_settings`` list, with host-specific settings neutralised or
  excluded (see ``EXCLUDED_SETTINGS`` / ``NEUTRAL_SETTINGS``);
* the built-in ``pg_type``, ``pg_range`` and ``pg_am`` rows and the built-in functions they name;
* the built-in namespaces and the source server version.

Output is deterministic: sorted, stable formatting, no timestamps. Every
setting is reported at its PostgreSQL default (``boot_val``), never at the
generating host's configured value, and the script fails if any value that
remains looks like a local path or host name.

Usage (from ``tessallite/services/gateway``)::

    python scripts/generate_pg_catalogue_layout.py \
        --dsn "host=127.0.0.1 port=55440 dbname=postgres user=postgres" \
        [--output src/jdbc/pg_catalogue_layout.json]

The password comes from ``PGPASSWORD`` or ``~/.pgpass`` (libpq), never from a
command-line argument. The session is opened read-only.
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import sys
from pathlib import Path
from typing import Callable, Iterable

FORMAT_VERSION = 1
FIRST_NORMAL_OBJECT_ID = 16384
CATALOGUE_SCHEMAS = ("information_schema", "pg_catalog")

# Settings that describe the generating host (file locations, sockets, key
# files). They are left out of the data file entirely.
EXCLUDED_SETTINGS = frozenset({
    "config_file", "data_directory", "hba_file", "ident_file",
    "external_pid_file", "unix_socket_directories", "unix_socket_group",
    "unix_socket_permissions", "krb_server_keyfile", "log_directory",
    "ssl_ca_file", "ssl_cert_file", "ssl_crl_dir", "ssl_crl_file",
    "ssl_dh_params_file", "ssl_key_file", "ssl_passphrase_command",
})
# Settings kept with a fixed neutral value instead of the host's.
NEUTRAL_SETTINGS = {
    "cluster_name": "",
    "listen_addresses": "localhost",
    "port": "5432",
}

# One fetch = (column names, rows). The script's only database access.
Fetch = Callable[[str], tuple[list[str], list[tuple]]]

_RELATIONS_SQL = """
SELECT n.nspname, c.relname, c.relkind, c.oid::int8
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname IN ('pg_catalog', 'information_schema') AND c.relkind IN ('r', 'v', 'm', 'p', 'f')
ORDER BY n.nspname, c.relname
"""
_COLUMNS_SQL = """
SELECT n.nspname, c.relname, a.attnum, a.attname,
       pg_catalog.format_type(a.atttypid, a.atttypmod),
       CASE WHEN t.typtype = 'd' THEN t.typbasetype ELSE a.atttypid END::int8,
       a.attnotnull
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
WHERE n.nspname IN ('pg_catalog', 'information_schema') AND c.relkind IN ('r', 'v', 'm', 'p', 'f')
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY n.nspname, c.relname, a.attnum
"""
_SETTINGS_SQL = "SELECT * FROM pg_catalog.pg_settings ORDER BY name"
_TYPES_SQL = f"SELECT * FROM pg_catalog.pg_type WHERE oid < {FIRST_NORMAL_OBJECT_ID} ORDER BY oid"
_PROCS_SQL = f"""
SELECT p.oid::int8, p.proname, p.pronamespace::int8, p.prorettype::int8,
       p.pronargs, p.proargtypes::text, p.prokind
FROM pg_catalog.pg_proc p
WHERE p.oid IN (
  SELECT unnest(ARRAY[typinput, typoutput, typreceive, typsend, typmodin,
                      typmodout, typanalyze, typsubscript]::oid[])
  FROM pg_catalog.pg_type WHERE oid < {FIRST_NORMAL_OBJECT_ID}
  UNION SELECT amhandler FROM pg_catalog.pg_am
  UNION SELECT rngcanonical FROM pg_catalog.pg_range
  UNION SELECT rngsubdiff FROM pg_catalog.pg_range)
ORDER BY p.oid
"""
_RANGES_SQL = """
SELECT rngtypid::int8, rngsubtype::int8, rngmultitypid::int8, rngcollation::int8,
       rngsubopc::int8, rngcanonical::oid::int8, rngsubdiff::oid::int8
FROM pg_catalog.pg_range ORDER BY rngtypid
"""
_ACCESS_METHODS_SQL = "SELECT oid::int8, amname, amhandler::oid::int8, amtype FROM pg_catalog.pg_am ORDER BY oid"
_NAMESPACES_SQL = f"""
SELECT nspname, oid::int8 FROM pg_catalog.pg_namespace
WHERE oid < {FIRST_NORMAL_OBJECT_ID} ORDER BY nspname
"""
_VERSION_SQL = "SELECT current_setting('server_version_num')"
# pg_type's regproc columns are reported as names; the imitation stores OIDs.
_TYPE_PROC_COLUMNS = (
    "typinput", "typoutput", "typreceive", "typsend", "typmodin", "typmodout",
    "typanalyze", "typsubscript",
)

_PATH_RE = re.compile(r"(?:^|[\s:=,'\"])(?:/[\w.@+-]+){2,}|^[A-Za-z]:\\")
_IPV4_RE = re.compile(r"\b(?!127\.0\.0\.1\b)(?!0\.0\.0\.0\b)\d{1,3}(?:\.\d{1,3}){3}\b")


class HostSpecificValueError(RuntimeError):
    """A value in the data file looks like it describes the generating host."""


def _text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "t" if value else "f"
    if isinstance(value, (list, tuple)):
        return "{" + ",".join("NULL" if v is None else str(v) for v in value) + "}"
    return str(value)


def _neutral_settings(columns: list[str], rows: Iterable[tuple], version: str) -> list[list]:
    """pg_settings at PostgreSQL defaults, host-specific entries removed."""
    out: list[list] = []
    index = {name: i for i, name in enumerate(columns)}
    for row in rows:
        values = [_text(v) for v in row]
        name = values[index["name"]]
        if name in EXCLUDED_SETTINGS:
            continue
        default = values[index["boot_val"]]
        if name in NEUTRAL_SETTINGS:
            default = NEUTRAL_SETTINGS[name]
        if name == "server_version":
            default = version
        values[index["setting"]] = default
        values[index["reset_val"]] = default
        values[index["boot_val"]] = default
        values[index["source"]] = "default"
        values[index["sourcefile"]] = None
        values[index["sourceline"]] = None
        values[index["pending_restart"]] = "f"
        out.append(values)
    return out


def check_no_host_values(layout: dict, host_names: Iterable[str] = ()) -> None:
    """Fail closed when any setting value looks like a local path or host name."""
    names = {h.lower() for h in host_names if h and h.lower() not in ("localhost",)}
    columns = layout["settings"]["columns"]
    value_columns = [columns.index(c) for c in ("setting", "boot_val", "reset_val", "sourcefile")]
    for row in layout["settings"]["rows"]:
        for i in value_columns:
            value = row[i]
            if not value:
                continue
            lowered = value.lower()
            if _PATH_RE.search(value) or _IPV4_RE.search(value) or any(h in lowered for h in names):
                raise HostSpecificValueError(
                    f"setting {row[0]!r} column {columns[i]!r} looks host-specific: {value!r}. "
                    "Add it to EXCLUDED_SETTINGS or NEUTRAL_SETTINGS."
                )


def generate_layout(fetch: Fetch, host_names: Iterable[str] = ()) -> dict:
    """Build the layout dict from a read-only fetch function."""
    _cols, version_rows = fetch(_VERSION_SQL)
    version_num = int(version_rows[0][0])
    if version_num // 10000 != 15:
        raise RuntimeError(f"expected a PostgreSQL 15 server, got server_version_num={version_num}")
    version = f"{version_num // 10000}.{version_num % 10000}"

    relations: dict[tuple[str, str], dict] = {}
    for schema, name, kind, oid in fetch(_RELATIONS_SQL)[1]:
        relations[(schema, name)] = {
            "schema": schema, "name": name, "kind": kind, "oid": int(oid), "columns": [],
        }
    for schema, name, attnum, attname, type_name, wire_oid, notnull in fetch(_COLUMNS_SQL)[1]:
        relation = relations.get((schema, name))
        if relation is not None:
            relation["columns"].append(
                [int(attnum), attname, type_name, int(wire_oid), bool(notnull)]
            )
    for relation in relations.values():
        relation["columns"].sort(key=lambda column: column[0])

    setting_columns, setting_rows = fetch(_SETTINGS_SQL)
    type_columns, type_rows = fetch(_TYPES_SQL)
    proc_rows = fetch(_PROCS_SQL)[1]
    proc_oid_by_name = {str(name): int(oid) for oid, name, *_rest in proc_rows}
    types = []
    for row in type_rows:
        values = [_text(v) for v in row]
        for column in _TYPE_PROC_COLUMNS:
            if column in type_columns:
                i = type_columns.index(column)
                values[i] = str(proc_oid_by_name.get(values[i], 0)) if values[i] not in (None, "-") else "0"
        types.append(values)

    layout = {
        "format_version": FORMAT_VERSION,
        "source": {"server_version": version, "server_version_num": str(version_num)},
        "namespaces": {str(n): int(o) for n, o in fetch(_NAMESPACES_SQL)[1]},
        "relations": [relations[key] for key in sorted(relations)],
        "settings": {
            "columns": list(setting_columns),
            "rows": _neutral_settings(list(setting_columns), setting_rows, version),
        },
        "types": {"columns": list(type_columns), "rows": types},
        "access_methods": {
            "columns": ["oid", "amname", "amhandler", "amtype"],
            "rows": [[int(r[0]), r[1], int(r[2]), r[3]] for r in fetch(_ACCESS_METHODS_SQL)[1]],
        },
        "ranges": {
            "columns": ["rngtypid", "rngsubtype", "rngmultitypid", "rngcollation",
                        "rngsubopc", "rngcanonical", "rngsubdiff"],
            "rows": [[int(v) for v in r] for r in fetch(_RANGES_SQL)[1]],
        },
        "procs": {
            "columns": ["oid", "proname", "pronamespace", "prorettype", "pronargs", "proargtypes", "prokind"],
            "rows": [[int(r[0]), r[1], int(r[2]), int(r[3]), int(r[4]), r[5], r[6]] for r in proc_rows],
        },
    }
    check_no_host_values(layout, host_names)
    return layout


def render(layout: dict) -> str:
    """Stable text form: one relation / row per line, sorted keys, no timestamps."""
    def dump(value) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    lines = ["{"]
    lines.append(f'"access_methods":{dump(layout["access_methods"])},')
    lines.append(f'"format_version":{dump(layout["format_version"])},')
    lines.append(f'"namespaces":{dump(layout["namespaces"])},')
    lines.append('"procs":{')
    lines.append(f'"columns":{dump(layout["procs"]["columns"])},')
    lines.append('"rows":[')
    lines.append(",\n".join(dump(r) for r in layout["procs"]["rows"]))
    lines.append("]},")
    lines.append(f'"ranges":{dump(layout["ranges"])},')
    lines.append('"relations":[')
    lines.append(",\n".join(dump(r) for r in layout["relations"]))
    lines.append("],")
    for key in ("settings", "types"):
        lines.append(f'"{key}":{{')
        lines.append(f'"columns":{dump(layout[key]["columns"])},')
        lines.append('"rows":[')
        lines.append(",\n".join(dump(r) for r in layout[key]["rows"]))
        lines.append("]},")
    lines.append(f'"source":{dump(layout["source"])}')
    lines.append("}")
    return "\n".join(lines) + "\n"


def _psycopg2_fetch(dsn: str) -> Fetch:
    try:
        import psycopg2  # dev-time tool only; not a gateway runtime dependency
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise SystemExit("psycopg2 is required to run the layout generator") from exc
    conn = psycopg2.connect(dsn)
    conn.set_session(readonly=True, autocommit=False)

    def fetch(sql: str):
        with conn.cursor() as cur:
            cur.execute(sql)
            return [d.name for d in cur.description], cur.fetchall()

    return fetch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dsn", required=True, help="libpq DSN of a PostgreSQL 15 server (no password)")
    parser.add_argument(
        "--output",
        default=str(Path(__file__).resolve().parents[1] / "src" / "jdbc" / "pg_catalogue_layout.json"),
    )
    args = parser.parse_args(argv)
    if re.search(r"password\s*=", args.dsn, re.IGNORECASE):
        parser.error("put the password in PGPASSWORD or ~/.pgpass, not in --dsn")
    fetch = _psycopg2_fetch(args.dsn)
    host_names = {socket.gethostname(), socket.getfqdn()}
    host_names.update(str(v) for _c, rows in [fetch("SELECT inet_server_addr()::text")] for (v,) in rows if v)
    layout = generate_layout(fetch, host_names)
    Path(args.output).write_text(render(layout), encoding="utf-8")
    print(f"wrote {args.output}: {len(layout['relations'])} relations, "
          f"{len(layout['settings']['rows'])} settings, {len(layout['types']['rows'])} types, "
          f"PostgreSQL {layout['source']['server_version']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
