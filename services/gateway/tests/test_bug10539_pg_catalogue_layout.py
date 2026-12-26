"""Bug-10539 L1 — the generated PostgreSQL catalogue layout and its loader.

Spec R1: the layout is generated from a real PostgreSQL 15 read-only, holds
every pg_catalog / information_schema relation with every column, the settings,
the built-in types and the source version; output is deterministic and carries
no value describing the generating host.

Execution scope: isolated (a fake fetch stands in for the server). Tier: T1.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from src.jdbc import pg_catalogue_layout as layout_mod

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "generate_pg_catalogue_layout.py"
_spec = importlib.util.spec_from_file_location("generate_pg_catalogue_layout", _SCRIPT)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)

_SETTING_COLUMNS = [
    "name", "setting", "unit", "category", "short_desc", "extra_desc", "context",
    "vartype", "source", "min_val", "max_val", "enumvals", "boot_val", "reset_val",
    "sourcefile", "sourceline", "pending_restart",
]


def _setting(name, setting, boot, source="default", sourcefile=None):
    return (name, setting, None, "Cat", "desc", None, "user", "string", source,
            None, None, None, boot, setting, sourcefile, None, False)


def _fake_fetch(settings=None, version="150019"):
    settings = settings if settings is not None else [
        _setting("DateStyle", "ISO, MDY", "ISO, MDY", "configuration file",
                 "/var/lib/postgresql/data/postgresql.conf"),
        _setting("data_directory", "/var/lib/postgresql/data", None, "override"),
        _setting("listen_addresses", "*", "localhost", "configuration file"),
        _setting("lc_messages", "en_US.utf8", ""),
        _setting("server_version", "15.19 (Debian 15.19-1.pgdg13+2)", "15.19 (Debian 15.19-1.pgdg13+2)"),
        _setting("TimeZone", "Etc/UTC", "GMT"),
    ]

    def fetch(sql: str):
        if "server_version_num" in sql:
            return ["v"], [(version,)]
        if "c.relkind IN" in sql and "a.attnum" not in sql:
            return ["n", "r", "k", "o"], [
                ("pg_catalog", "pg_type", "r", 1247),
                ("information_schema", "tables", "v", 13300),
            ]
        if "a.attnum" in sql:
            return ["n", "r", "a", "an", "t", "o", "nn"], [
                ("pg_catalog", "pg_type", 2, "typname", "name", 19, True),
                ("pg_catalog", "pg_type", 1, "oid", "oid", 26, True),
                ("information_schema", "tables", 1, "table_catalog",
                 "information_schema.sql_identifier", 19, False),
            ]
        if "pg_settings" in sql:
            return list(_SETTING_COLUMNS), list(settings)
        if "FROM pg_catalog.pg_range ORDER" in sql:
            return ["t", "s", "m", "c", "o", "cn", "d"], [(3904, 23, 4451, 0, 1978, 3914, 3922)]
        if "pg_am " in sql:
            return ["oid", "amname", "amhandler", "amtype"], [(403, "btree", 330, "i")]
        if "pg_proc" in sql:
            return ["oid", "proname", "ns", "ret", "n", "args", "k"], [
                (2406, "boolrecv", 11, 16, 1, "2281", "f"),
                (2405, "int4recv", 11, 23, 1, "2281", "f"),
            ]
        if "FROM pg_catalog.pg_type" in sql:
            return ["oid", "typname", "typreceive"], [(23, "int4", "int4recv"), (16, "bool", "boolrecv")]
        if "pg_namespace" in sql:
            return ["n", "o"], [("pg_catalog", 11), ("public", 2200)]
        raise AssertionError(sql)

    return fetch


def test_generator_output_is_deterministic_and_sorted():
    first = gen.render(gen.generate_layout(_fake_fetch()))
    second = gen.render(gen.generate_layout(_fake_fetch()))
    assert first == second
    data = json.loads(first)
    assert [(r["schema"], r["name"]) for r in data["relations"]] == [
        ("information_schema", "tables"), ("pg_catalog", "pg_type"),
    ]
    pg_type = data["relations"][1]
    assert [c[1] for c in pg_type["columns"]] == ["oid", "typname"]
    assert data["source"] == {"server_version": "15.19", "server_version_num": "150019"}
    # regproc columns are stored as the function's OID
    assert data["types"]["rows"] == [["23", "int4", "2405"], ["16", "bool", "2406"]]


def test_generator_neutralises_and_excludes_host_settings():
    data = gen.generate_layout(_fake_fetch())
    rows = {row[0]: row for row in data["settings"]["rows"]}
    assert "data_directory" not in rows
    assert rows["listen_addresses"][1] == "localhost"
    assert rows["TimeZone"][1] == "GMT"            # PostgreSQL default, not the host's
    assert rows["lc_messages"][1] == ""
    assert rows["server_version"][1] == "15.19"    # no packaging suffix
    for row in rows.values():
        assert row[8] == "default" and row[14] is None and row[15] is None


def test_generator_fails_closed_on_a_host_path_or_name():
    leaking = _fake_fetch(settings=[_setting("archive_command", "cp %p /mnt/backup/%f", "cp %p /mnt/backup/%f")])
    with pytest.raises(gen.HostSpecificValueError, match="archive_command"):
        gen.generate_layout(leaking)
    named = _fake_fetch(settings=[_setting("application_name", "buildhost-7", "buildhost-7")])
    with pytest.raises(gen.HostSpecificValueError, match="application_name"):
        gen.generate_layout(named, host_names={"buildhost-7"})
    ip = _fake_fetch(settings=[_setting("application_name", "10.1.2.3", "10.1.2.3")])
    with pytest.raises(gen.HostSpecificValueError):
        gen.generate_layout(ip)


def test_generator_refuses_a_server_that_is_not_postgresql_15():
    with pytest.raises(RuntimeError, match="PostgreSQL 15"):
        gen.generate_layout(_fake_fetch(version="160004"))


def test_checked_in_layout_is_the_generators_canonical_form():
    text = layout_mod.LAYOUT_PATH.read_text(encoding="utf-8")
    raw = json.loads(text)
    assert gen.render(raw) == text
    gen.check_no_host_values(raw)
    names = {row[0] for row in raw["settings"]["rows"]}
    assert not names & gen.EXCLUDED_SETTINGS


def test_checked_in_layout_covers_the_postgresql_15_catalogue():
    layout = layout_mod.load_layout()
    assert layout.server_version.startswith("15.")
    pg_catalog = [r for (schema, _n), r in layout.relations.items() if schema == "pg_catalog"]
    info = [r for (schema, _n), r in layout.relations.items() if schema == "information_schema"]
    assert len(pg_catalog) == 139
    assert len(info) >= 60
    assert sum(len(r.columns) for r in pg_catalog) >= 1300
    assert all(r.columns for r in layout.relations.values())
    index = layout.relation("pg_catalog", "pg_index")
    assert "indnkeyatts" in [c.name for c in index.columns]
    columns = layout.relation("information_schema", "columns")
    # a domain column goes on the wire as its base type (sql_identifier -> name)
    table_name = next(c for c in columns.columns if c.name == "table_name")
    assert table_name.type_name == "information_schema.sql_identifier" and table_name.oid == 19
    assert len(layout.setting_rows) > 300
    assert len(layout.type_rows) > 600


def test_layout_is_loaded_once_per_process():
    assert layout_mod.load_layout() is layout_mod.load_layout()


def test_reported_version_and_settings_follow_the_layout(monkeypatch):
    monkeypatch.delenv("GATEWAY_PG_VERSION", raising=False)
    layout = layout_mod.load_layout()
    assert layout_mod.reported_server_version() == layout.server_version
    assert layout_mod.reported_server_version_num() == layout.server_version_num
    assert layout_mod.reported_version_string().startswith(f"PostgreSQL {layout.server_version} ")
    assert layout_mod.setting_value("server_version") == layout.server_version
    assert layout_mod.setting_value("SERVER_VERSION_NUM") == layout.server_version_num
    assert layout_mod.setting_value("max_index_keys") == "32"
    assert layout_mod.setting_value("TimeZone") == "UTC"
    assert layout_mod.setting_value("client_encoding") == "UTF8"
    assert layout_mod.setting_value("work_mem") == "4096"   # any PostgreSQL setting answers
    assert layout_mod.setting_value("no_such_setting") is None


def test_reporting_a_different_postgres_major_refuses_listener_startup(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from src.jdbc import server

    monkeypatch.setenv("GATEWAY_PG_VERSION", "16.4")
    monkeypatch.setattr(server, "validate_transport_security", lambda _: None)
    bind = AsyncMock()
    monkeypatch.setattr(server.asyncio, "start_server", bind)
    with pytest.raises(ValueError, match="GATEWAY_PG_VERSION must be a PostgreSQL 15.x version"):
        asyncio.run(server.start_jdbc_server())
    bind.assert_not_awaited()
