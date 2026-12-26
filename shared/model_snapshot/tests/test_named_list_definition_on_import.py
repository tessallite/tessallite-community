"""Bug-11068: a named list of a structured kind carries its definition.

Two guards:

* an imported snapshot that holds a Top N / Filtered / Fixed / SQL list
  without its structured definition is refused with a message naming the list
  (an in-place version restore is not an import and is not refused);
* every demo seed source ships such lists with the definition the web list
  editor writes, so a fresh install and a reseed produce lists that return
  members.
"""
from __future__ import annotations

import importlib
import json
import sys
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from shared.model_snapshot.rehydrator import (
    RehydrationMode,
    SnapshotSchemaError,
    _insert_named_sets,
    rehydrate_into_live,
)
from shared.named_list_compiler import (
    STRUCTURED_LIST_TYPES,
    compile_definition,
    missing_definition_error,
)

_TESSALLITE = Path(__file__).resolve().parents[3]
_SEED_BUNDLE = _TESSALLITE / "seeds" / "acme-demo" / "project.json"
_SCRIPTS = _TESSALLITE / "scripts"

_TOP_N = {"type": "topN", "entity": "country", "count": 5, "measure": "amount",
          "direction": "top"}


def _db():
    db = AsyncMock()
    result = MagicMock()
    result.all.return_value = []
    db.execute = AsyncMock(return_value=result)
    return db


def _row(name: str, list_type: str | None, definition: Any = None) -> dict:
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()), "name": name, "scope": 1,
        "expression": compile_definition(_TOP_N),
    }
    if list_type is not None:
        row["list_type"] = list_type
    if definition is not None:
        row["builder_definition"] = definition
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("list_type", STRUCTURED_LIST_TYPES)
async def test_import_refuses_structured_list_without_definition(list_type):
    snap = {"named_sets": [
        _row("Good", "dynamic_top_n", _TOP_N),
        _row("Top 5 Countries", list_type),
    ]}
    db = _db()

    with pytest.raises(SnapshotSchemaError) as raised:
        await _insert_named_sets(uuid.uuid4(), snap, db)

    message = str(raised.value)
    assert "'Top 5 Countries'" in message
    assert repr(list_type) in message
    assert "structured definition" in message
    # Refused before anything is written.
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_import_accepts_lists_that_carry_their_definition_and_advanced_lists():
    snap = {"named_sets": [
        _row("Top 5 Countries", "dynamic_top_n", _TOP_N),
        _row("Written by hand", "advanced_mdx"),
        _row("No kind stored", None),
    ]}
    db = _db()

    await _insert_named_sets(uuid.uuid4(), snap, db)

    assert db.execute.await_count > 0


@pytest.mark.asyncio
async def test_version_restore_succeeds_and_reports_the_list_in_model_health(monkeypatch):
    """A restore puts back a version the model already stored; the user cannot
    edit a stored version, so it is not refused. Each restored list is handed
    to the Model Health report, which lists the one without its definition."""
    reported = AsyncMock()
    monkeypatch.setattr(
        "shared.model_snapshot.rehydrator.reconcile_named_list_definition_alert",
        reported,
    )
    broken = _row("Top 5 Countries", "dynamic_top_n")
    sound = _row("Top 5 Channels", "dynamic_top_n", _TOP_N)
    model_id = uuid.uuid4()
    db = _db()

    await _insert_named_sets(
        model_id, {"named_sets": [broken, sound]}, db, mode=RehydrationMode.RESTORE,
    )

    assert db.execute.await_count > 0
    calls = {c.kwargs["name"]: c.kwargs for c in reported.await_args_list}
    assert set(calls) == {"Top 5 Countries", "Top 5 Channels"}
    assert calls["Top 5 Countries"]["model_id"] == model_id
    assert str(calls["Top 5 Countries"]["named_set_id"]) == broken["id"]
    assert calls["Top 5 Countries"]["builder_definition"] is None
    assert calls["Top 5 Channels"]["builder_definition"] == _TOP_N


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(RehydrationMode))
async def test_import_and_version_restore_refuse_names_the_model_does_not_have(mode):
    """Bug-13434: the whole write is refused before the database is used, and
    every such name is listed. A list may build on another list of the model."""
    def written(name, expression):
        return {"id": str(uuid.uuid4()), "name": name, "expression": expression, "list_type": "advanced_mdx"}

    snap = {"schema_version": 12, "named_sets": [
        written("Shops", "{[Dimensions].[shop].Members}"), written("Built on it", "Head([Shops], 3)"),
        written("By profit", "TopCount([Shops], 5, [Measures].[profit])"),
    ]}
    with pytest.raises(SnapshotSchemaError) as refused:
        await rehydrate_into_live(uuid.uuid4(), snap, None, mode=mode)
    message = str(refused.value)
    assert "Named set 'Shops'" in message and "[Dimensions].[shop]" in message
    assert "Named set 'By profit'" in message and "[Measures].[profit]" in message
    assert "'Built on it'" not in message


@pytest.mark.asyncio
async def test_import_does_not_touch_the_model_health_report(monkeypatch):
    reported = AsyncMock()
    monkeypatch.setattr(
        "shared.model_snapshot.rehydrator.reconcile_named_list_definition_alert",
        reported,
    )
    await _insert_named_sets(
        uuid.uuid4(), {"named_sets": [_row("Top", "dynamic_top_n", _TOP_N)]}, _db(),
    )
    reported.assert_not_awaited()


# ---- Demo seed sources -----------------------------------------------------

def _walk_named_sets(node: Any, path: str = "$") -> list[tuple[str, dict]]:
    found: list[tuple[str, dict]] = []
    if isinstance(node, dict):
        rows = node.get("named_sets")
        if isinstance(rows, list):
            for index, row in enumerate(rows):
                if isinstance(row, dict):
                    found.append((f"{path}.named_sets[{index}]", row))
        for key, value in node.items():
            found.extend(_walk_named_sets(value, f"{path}.{key}"))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found.extend(_walk_named_sets(value, f"{path}[{index}]"))
    return found


def test_seed_bundle_lists_carry_their_definitions():
    """Live rows and every stored version snapshot of the demo bundle."""
    payload = json.loads(_SEED_BUNDLE.read_text(encoding="utf-8-sig"))
    rows = _walk_named_sets(payload)
    structured = [
        (path, row) for path, row in rows
        if row.get("list_type") in STRUCTURED_LIST_TYPES
    ]
    assert structured, "the demo bundle must contain named lists of a structured kind"

    failures: list[str] = []
    for path, row in structured:
        missing = missing_definition_error(
            row.get("name"), row.get("list_type"), row.get("builder_definition"),
        )
        if missing:
            failures.append(f"{path}: {missing}")
            continue
        if row["list_type"] == "sql_fixed":
            continue  # resolved from stored members, never compiled to MDX
        # The stored expression is the one the model service compiles from
        # the definition, as on a save from the web list editor.
        compiled = compile_definition(row["builder_definition"])
        if row.get("expression") != compiled:
            failures.append(
                f"{path} ({row.get('name')}): expression {row.get('expression')!r} "
                f"is not the one its definition compiles to ({compiled!r})"
            )
    assert not failures, "\n".join(failures)


def _seed_script_specs() -> list[tuple[str, dict]]:
    sys.path.insert(0, str(_SCRIPTS))
    try:
        multimodel = importlib.import_module("seed_demo_named_sets_multimodel")
        for_help = importlib.import_module("seed_demo_named_sets_for_help")
    finally:
        sys.path.remove(str(_SCRIPTS))
    specs = [
        (f"multimodel:{slug}", spec)
        for slug, model_specs in multimodel.MODELS.items()
        for spec in model_specs
    ]
    specs += [(f"for_help:{for_help.MODEL}", spec) for spec in for_help.SETS]
    return specs


def test_seed_scripts_send_every_list_with_its_definition():
    specs = _seed_script_specs()
    assert specs
    for origin, spec in specs:
        assert spec["list_type"] in STRUCTURED_LIST_TYPES, (origin, spec["name"])
        assert missing_definition_error(
            spec["name"], spec["list_type"], spec.get("builder_definition"),
        ) is None, (origin, spec["name"])
        # The definition is one the model service can compile, and the script
        # leaves the expression to the service.
        assert compile_definition(spec["builder_definition"])
        assert "expression" not in spec, (origin, spec["name"])


def test_seed_script_lists_name_only_measures_the_bundle_defines():
    """The seed scripts and the seed bundle describe the same demo: every
    measure a seed-script list ranks or filters on exists in the bundle model
    the list is written to (Bug-17611)."""
    bundle = json.loads(_SEED_BUNDLE.read_text())
    measures = {
        model["model"]["slug"]: {measure["name"] for measure in model["measures"]}
        for model in bundle["models"]
    }
    failures = []
    for origin, spec in _seed_script_specs():
        slug = origin.split(":", 1)[1]
        definition = spec["builder_definition"]
        names = [definition.get("measure")] + [
            condition.get("field") for condition in definition.get("conditions", [])
        ]
        failures += [
            f"{origin}: {spec['name']} names unknown measure {name!r}"
            for name in filter(None, names) if name not in measures.get(slug, set())
        ]
    assert not failures, "\n".join(failures)


def test_reseed_creates_missing_lists_and_repairs_a_list_stored_without_its_definition(
    monkeypatch,
):
    """A reseed leaves every list of the spec with its definition: a missing
    list is created with it, a stored list without it is updated and keeps its
    certification status, and a list already right is not written again."""
    sys.path.insert(0, str(_SCRIPTS))
    try:
        multimodel = importlib.import_module("seed_demo_named_sets_multimodel")
    finally:
        sys.path.remove(str(_SCRIPTS))
    specs = multimodel.MODELS["modely"]
    broken, right, absent = specs[0], specs[1], specs[2:]
    stored = {
        "id-broken": {
            "id": "id-broken", "name": broken["name"],
            "list_type": broken["list_type"], "builder_definition": None,
            "certification_status": "certified",
        },
        "id-right": {
            "id": "id-right", "name": right["name"],
            "list_type": right["list_type"],
            "builder_definition": right["builder_definition"],
            "certification_status": "certified",
        },
    }
    writes: list[tuple[str, str, dict]] = []

    def fake_req(method, url, token=None, body=None):
        if method == "GET":
            return 200, [dict(row) for row in stored.values()]
        writes.append((method, url.rsplit("/", 1)[-1], body))
        if method == "POST":
            row = {"id": f"id-{len(stored)}", "certification_status": "draft", **body}
            stored[row["id"]] = row
            return 201, row
        row = stored[url.rsplit("/", 1)[-1]]
        if "builder_definition" in body:
            # the service returns a certified list to draft on a definition change
            row.update(body, certification_status="draft")
        else:
            row.update(body)
        return 200, dict(row)

    monkeypatch.setattr(multimodel, "req", fake_req)

    changed = multimodel.seed_lists("token", "project", "model", "modely", specs)

    assert changed == 1 + len(absent)
    assert stored["id-broken"]["builder_definition"] == broken["builder_definition"]
    assert stored["id-broken"]["certification_status"] == "certified"
    assert not [w for w in writes if w[1] == "id-right"], "an unchanged list is not written"
    created = [body for method, _, body in writes if method == "POST"]
    assert [body["name"] for body in created] == [spec["name"] for spec in absent]
    for row in stored.values():
        assert missing_definition_error(
            row["name"], row["list_type"], row["builder_definition"],
        ) is None

    # A second run finds nothing to do.
    writes.clear()
    assert multimodel.seed_lists("token", "project", "model", "modely", specs) == 0
    assert writes == []

    # A successful HTTP response can still leave a repaired list in draft.
    stored["id-broken"].update(builder_definition=None, certification_status="certified")

    def refused_certification(method, url, token=None, body=None):
        if method == "PATCH" and "certification_status" in body:
            return 200, dict(stored["id-broken"])
        return fake_req(method, url, token, body)

    monkeypatch.setattr(multimodel, "req", refused_certification)
    assert multimodel.seed_lists("token", "project", "model", "modely", specs) == -1
