"""Translate catalogue metadata into the importer's table and field records."""
from __future__ import annotations

import re
from typing import Any

import httpx
from fastapi import HTTPException

from shared.connector_qualify import registered_relation
from shared.type_family import parse_scalar_type


def _text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError
    value.encode("utf-8")  # Reject unpaired surrogates before persistence.
    return value


def _name(value: Any, limit: int = 255) -> str:
    name = _text(value)
    if not name.strip() or len(name) > limit:
        raise ValueError
    return name


def _rows(value: Any) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError
    return value


def _object(value: Any) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError
    return value


def _datahub(row: dict) -> dict:
    entity = _object(row["entity"])
    edited = _object(entity.get("editableSchemaMetadata"))
    descriptions = {
        _name(info["fieldPath"]): _text(info.get("description"))
        for info in _rows(edited.get("editableSchemaFieldInfo", []))
    }
    fields = []
    schema = _object(entity.get("schemaMetadata"))
    for field in _rows(schema.get("fields", [])):
        name = _name(field["fieldPath"])
        fields.append({
            "name": name,
            "data_type": _text(field.get("nativeDataType")),
            "description": descriptions.get(name) or _text(field.get("description")),
        })
    physical = _name(entity["name"], 512)
    return {
        "physical_name": physical,
        "name": _name(physical.rsplit(".", 1)[-1]),
        "description": _text(_object(entity.get("editableProperties")).get("description"))
        or _text(_object(entity.get("properties")).get("description")),
        "fields": fields,
    }


def _openmetadata_type(column: dict) -> str:
    declared = _text(column.get("dataType")).strip()
    if declared.upper() == "TIMESTAMPZ":
        declared = "TIMESTAMPTZ"
    if declared.upper() not in {"TIMESTAMPTZ", "TIMESTAMP", "DATETIME", "TIME"}:
        return declared

    # Display text can be a label. Accept only a complete declaration of
    # the same scalar kind, including agreement on the time zone.
    display = _text(column.get("dataTypeDisplay")).strip()
    if not re.fullmatch(
        r"[a-z][a-z0-9_]*(?:\s*\(\s*[0-9]+\s*\))?(?:\s+with(?:out)?\s+time\s+zone)?",
        display, re.I | re.ASCII,
    ):
        return declared
    detail = parse_scalar_type(display)
    expected = parse_scalar_type(declared)
    if detail and expected and detail.this == expected.this:
        return display
    return declared


def _rest_table(row: dict, *, openmetadata: bool) -> dict:
    name = _name(row["name"])
    if openmetadata:
        database = _object(row.get("database")).get("name")
        schema = _object(row.get("databaseSchema")).get("name")
        qualified = _text(row.get("fullyQualifiedName"))
        if qualified:
            # The service identifies the catalogue entry, not a SQL namespace.
            parts = qualified.split(".")
            if len(parts) != 4 or parts[-1] != name or not all(p.strip() for p in parts):
                raise ValueError
            database = database or parts[1]
            schema = schema or parts[2]
        if database and not schema:
            raise ValueError
        components = [_name(part) for part in (database, schema, name) if part is not None]
        if any("." in part for part in components):
            raise ValueError
        physical = ".".join(components)
    else:
        schema = row.get("schema_name") or row.get("schema")
        if isinstance(schema, dict):
            schema = schema.get("name")
        physical = name
        if schema and not name.startswith(_name(schema) + "."):
            physical = f"{schema}.{name}"
    return {
        "physical_name": _name(physical, 512),
        "name": name,
        "description": _text(row.get("description")),
        "fields": [
            {
                "name": _name(col["name"]),
                "data_type": _openmetadata_type(col) if openmetadata else _text(col.get("column_type")),
                "description": _text(col.get("description")),
            }
            for col in _rows(row.get("columns", []))
        ],
    }


def catalog_tables(response: httpx.Response, vendor: str) -> list[dict]:
    """Reject a malformed or partial page before creating any draft objects."""
    if not response.is_success:
        raise HTTPException(status_code=502, detail=f"{vendor} returned {response.status_code}")
    try:
        payload = response.json()
        if vendor == "DataHub":
            if _object(payload).get("errors"):
                raise ValueError
            rows = _rows(payload["data"]["search"]["searchResults"])
            tables = [_datahub(row) for row in rows]
        else:
            openmetadata = vendor == "OpenMetadata"
            rows = _rows(payload["data"] if openmetadata else payload)
            tables = [_rest_table(row, openmetadata=openmetadata) for row in rows]
        for table in tables:
            relation = registered_relation(table["physical_name"])
            if any(not part.name.strip() for part in relation.parts):
                raise ValueError
            names = [field["name"] for field in table["fields"]]
            if len(set(names)) != len(names):
                raise ValueError
        return tables
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise HTTPException(status_code=502, detail=f"{vendor} returned an invalid catalog response") from exc
