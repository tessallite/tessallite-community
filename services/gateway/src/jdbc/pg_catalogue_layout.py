"""The PostgreSQL 15 catalogue layout the JDBC catalogue imitation is built from.

Bug-10539 (spec ``docs/architecture/architecture_jdbc-catalogue-fidelity.md``).
``pg_catalogue_layout.json`` is generated once from a real PostgreSQL 15 by
``scripts/generate_pg_catalogue_layout.py`` and checked in. It holds every
``pg_catalog`` / ``information_schema`` relation with every column, the server
settings at PostgreSQL defaults, the built-in types and the source version.

This module is the one owner of:

* the layout (loaded once per process, cached);
* the version the gateway reports (``version()``, ``server_version``,
  ``server_version_num``, the startup ``ParameterStatus``);
* the setting values the gateway reports (``pg_settings``,
  ``current_setting()``, ``SHOW``): the layout's defaults with the Tessallite
  overlays below.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from shared.catalog_naming import FIELD_NAME_MAX_LENGTH, KPI_FIELD_PREFIX

LAYOUT_PATH = Path(__file__).with_name("pg_catalogue_layout.json")

# The longest field name a governed field surface can publish, in UTF-8 bytes
# (at most four a character). A relation's fields load after a client may have
# read the identifier limit, so the reported limit covers them in advance.
FIELD_NAME_MAX_BYTES = len(KPI_FIELD_PREFIX.encode("utf-8")) + 4 * FIELD_NAME_MAX_LENGTH


@dataclass(frozen=True)
class LayoutColumn:
    attnum: int
    name: str
    type_name: str   # PostgreSQL spelling (format_type), e.g. "name", "text[]"
    oid: int         # type OID a RowDescription carries (a domain's base type)
    notnull: bool


@dataclass(frozen=True)
class LayoutRelation:
    schema: str
    name: str
    kind: str
    oid: int
    columns: tuple[LayoutColumn, ...]


@dataclass(frozen=True)
class CatalogueLayout:
    server_version: str
    server_version_num: str
    namespaces: dict[str, int]
    relations: dict[tuple[str, str], LayoutRelation]
    setting_columns: tuple[str, ...]
    setting_rows: tuple[tuple, ...]
    type_columns: tuple[str, ...]
    type_rows: tuple[tuple, ...]
    proc_columns: tuple[str, ...]
    proc_rows: tuple[tuple, ...]
    access_method_columns: tuple[str, ...]
    access_method_rows: tuple[tuple, ...]
    range_columns: tuple[str, ...]
    range_rows: tuple[tuple, ...]

    def relation(self, schema: str, name: str) -> LayoutRelation | None:
        return self.relations.get((schema, name))


@lru_cache(maxsize=1)
def load_layout() -> CatalogueLayout:
    """Parse the checked-in data file once per process."""
    raw = json.loads(LAYOUT_PATH.read_text(encoding="utf-8"))
    relations = {}
    for rel in raw["relations"]:
        relations[(rel["schema"], rel["name"])] = LayoutRelation(
            schema=rel["schema"],
            name=rel["name"],
            kind=rel["kind"],
            oid=int(rel["oid"]),
            columns=tuple(LayoutColumn(*column) for column in rel["columns"]),
        )
    return CatalogueLayout(
        server_version=raw["source"]["server_version"],
        server_version_num=raw["source"]["server_version_num"],
        namespaces=dict(raw["namespaces"]),
        relations=relations,
        setting_columns=tuple(raw["settings"]["columns"]),
        setting_rows=tuple(tuple(row) for row in raw["settings"]["rows"]),
        type_columns=tuple(raw["types"]["columns"]),
        type_rows=tuple(tuple(row) for row in raw["types"]["rows"]),
        proc_columns=tuple(raw["procs"]["columns"]),
        proc_rows=tuple(tuple(row) for row in raw["procs"]["rows"]),
        access_method_columns=tuple(raw["access_methods"]["columns"]),
        access_method_rows=tuple(tuple(row) for row in raw["access_methods"]["rows"]),
        range_columns=tuple(raw["ranges"]["columns"]),
        range_rows=tuple(tuple(row) for row in raw["ranges"]["rows"]),
    )


# ---------------------------------------------------------------------------
# Reported version
# ---------------------------------------------------------------------------

def reported_server_version() -> str:
    """``server_version``: the layout's source version.

    ``GATEWAY_PG_VERSION`` (documented in ``.env.example``) still overrides it
    for an operator who must present another 15.x version.
    """
    layout = load_layout()
    override = os.environ.get("GATEWAY_PG_VERSION")
    if not override:
        return layout.server_version
    major = int(layout.server_version_num) // 10000
    if not re.fullmatch(rf"{major}\.[0-9]{{1,4}}", override):
        raise ValueError(f"GATEWAY_PG_VERSION must be a PostgreSQL {major}.x version.")
    return override


def reported_server_version_num() -> str:
    """``server_version_num`` derived from the reported version (15.19 -> 150019)."""
    major, minor = reported_server_version().split()[0].split(".")[:2]
    return str(int(major) * 10000 + int(minor))


def reported_version_string() -> str:
    """``version()``."""
    return f"PostgreSQL {reported_server_version()} (Tessallite Gateway)"


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _overlays() -> dict[str, str]:
    """Values the gateway reports instead of the PostgreSQL defaults.

    They agree with the startup ParameterStatus block and the listener's
    behaviour (UTF-8 text, ISO dates, UTC, standard strings).
    """
    return {
        "server_version": reported_server_version(),
        "server_version_num": reported_server_version_num(),
        "server_encoding": "UTF8",
        "client_encoding": "UTF8",
        "DateStyle": "ISO, MDY",
        "IntervalStyle": "postgres",
        "TimeZone": "UTC",
        "timezone_abbreviations": "Default",
        "log_timezone": "UTC",
        "standard_conforming_strings": "on",
        "integer_datetimes": "on",
        "max_index_keys": "32",
        "max_identifier_length": str(FIELD_NAME_MAX_BYTES),
        "transaction_read_only": "on",
        "default_transaction_read_only": "on",
        "in_hot_standby": "off",
        "transaction_isolation": "read committed",
        "default_transaction_isolation": "read committed",
        "is_superuser": "off",
        "session_authorization": "tessallite",
        "extra_float_digits": "3",
        "lc_collate": "en_US.UTF-8",
        "lc_ctype": "en_US.UTF-8",
    }


@lru_cache(maxsize=1)
def _settings_cached(
    version_key: str,
) -> tuple[tuple[str, ...], tuple[tuple, ...], dict[str, tuple[str, str]]]:
    layout = load_layout()
    columns = layout.setting_columns
    index = {name: i for i, name in enumerate(columns)}
    overlays = _overlays()
    rows: list[tuple] = []
    values: dict[str, tuple[str, str]] = {}
    for row in layout.setting_rows:
        row = list(row)
        name = row[index["name"]]
        if name in overlays:
            value = overlays[name]
            row[index["setting"]] = value
            row[index["reset_val"]] = value
            if name == "server_version_num":
                row[index["min_val"]] = row[index["max_val"]] = value
            if name in ("server_version", "server_version_num"):
                row[index["boot_val"]] = value
        rows.append(tuple(row))
        values[name.lower()] = (name, row[index["setting"]])
    # is_superuser / session_authorization are SHOW-able but not listed in
    # pg_settings (GUC_NO_SHOW_ALL), exactly as in PostgreSQL.
    for name, value in overlays.items():
        values.setdefault(name.lower(), (name, value))
    return columns, tuple(rows), values


def settings_rows() -> tuple[tuple[str, ...], tuple[tuple, ...]]:
    """``pg_settings`` columns and rows as the gateway reports them."""
    columns, rows, _values = _settings_cached(reported_server_version())
    return columns, rows


def setting(name: str) -> tuple[str, str] | None:
    """``(canonical name, value)`` of a setting, matched case-insensitively."""
    _columns, _rows, values = _settings_cached(reported_server_version())
    return values.get(name.lower())


def setting_value(name: str) -> str | None:
    """``current_setting(name)`` / ``SHOW name``; None for an unknown setting."""
    found = setting(name)
    return found[1] if found else None
