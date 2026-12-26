"""Every seeded demo pocket is a slice of its model.

A pocket whose defining SQL reads a source table directly is refused by the
product's pocket validation, so it can never be built or serve a query; the
shipped demo carried one on ``modely`` (``select * from
demo_data.dim_auth_method``). This runs the product's own rule over every
pocket of every seed source: the query router's parser states the facts
(``/validate`` returns the same ones) and
``shared.pocket.structure.collect_pocket_structure_violations`` judges them,
as the model service does on create, validate and refresh. The WHERE columns
must be fields of the pocket's own model.

A pure function of the shipped files: no database, no live stack.
"""
from __future__ import annotations

import importlib
import json
import sys
import uuid
from pathlib import Path

import pytest

from shared.pocket.structure import collect_pocket_structure_violations
from src.parsing.sql_parser import parse_sql_to_ir

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[4]
_TESSALLITE = _REPO / "tessallite"
_SEED = _TESSALLITE / "seeds" / "acme-demo" / "project.json"
_SCRIPTS = _TESSALLITE / "scripts"
_HOSTED_MODELY_SPEC = _REPO / "deploy" / "hosted-demo" / "modely" / "acceleration_spec.json"


def _bundle() -> dict:
    return json.loads(_SEED.read_text(encoding="utf-8-sig"))


def _model_fields() -> dict[str, set[str]]:
    """Model slug -> lower-cased names of its dimensions and measures."""
    return {
        model["model"]["slug"]: {
            str(row["name"]).lower()
            for family in ("dimensions", "measures")
            for row in model.get(family) or []
        }
        for model in _bundle()["models"]
    }


def _seeded_pockets() -> list[tuple[str, str, str]]:
    """``(origin, model slug, defining SQL)`` for every seeded pocket."""
    found: list[tuple[str, str, str]] = []
    for model in _bundle()["models"]:
        slug = model["model"]["slug"]
        for row in model.get("pockets") or []:
            found.append((f"project.json:{slug}", slug, row["defining_sql"]))
        for version in model.get("model_versions") or []:
            number = version.get("version_number")
            for row in (version.get("snapshot_json") or {}).get("pockets") or []:
                found.append(
                    (f"project.json:{slug}:version {number}", slug, row["defining_sql"])
                )
    sys.path.insert(0, str(_SCRIPTS))
    try:
        script = importlib.import_module("seed_demo_pockets_multimodel")
    finally:
        sys.path.remove(str(_SCRIPTS))
    for slug, specs in script.POCKETS.items():
        for pocket in specs:
            found.append((f"seed_demo_pockets_multimodel.py:{pocket['id']}", slug, pocket["defining_sql"]))
    spec = json.loads(_HOSTED_MODELY_SPEC.read_text(encoding="utf-8"))
    found.append(
        ("hosted-demo/modely/acceleration_spec.json", spec["model_slug"],
         spec["pocket"]["defining_sql"])
    )
    return found


def _violations(slug: str, sql: str) -> list[str]:
    logical = parse_sql_to_ir(sql.strip().rstrip(";").strip(), str(uuid.uuid4()))
    facts = {
        "select_star": logical.select_star,
        "from_tables": logical.from_tables,
        "has_complex_sql": logical.has_complex_sql,
        "has_unresolvable_where": logical.has_unresolvable_where,
        "grain": logical.grain,
        "limit": logical.limit,
        "offset": logical.offset,
        "has_distinct": logical.has_distinct,
        "filters": [vars(item) for item in logical.filters],
    }
    problems = [
        f"{v.code}: {v.message}"
        for v in collect_pocket_structure_violations(facts, slug)
    ]
    fields = _model_fields()[slug]
    unknown = sorted({
        f.dimension_name for f in logical.filters
        if f.dimension_name.lower() not in fields
    })
    if unknown:
        problems.append(f"WHERE names fields the model does not have: {unknown}")
    return problems


def test_every_seeded_pocket_is_a_slice_of_its_model():
    pockets = _seeded_pockets()
    assert pockets, "the demo seed sources must carry at least one pocket"
    assert any(slug == "modely" for _origin, slug, _sql in pockets)

    failures = [
        f"{origin}: {sql.strip()!r}: {problems}"
        for origin, slug, sql in pockets
        if (problems := _violations(slug, sql))
    ]
    assert not failures, "\n".join(failures)


def test_the_rule_refuses_a_pocket_that_reads_a_source_table():
    """The defect this guards: the old demo pocket, as it was shipped."""
    problems = _violations("modely", "select * from demo_data.dim_auth_method\n")
    assert any(p.startswith("FROM_NOT_MODEL") for p in problems), problems


def test_the_bundle_and_the_seed_script_define_the_same_modely_pocket():
    in_bundle = {
        sql.strip() for origin, slug, sql in _seeded_pockets()
        if slug == "modely" and origin.startswith("project.json")
    }
    in_script = {
        sql.strip() for origin, slug, sql in _seeded_pockets()
        if slug == "modely" and origin.startswith("seed_demo_pockets_multimodel")
    }
    assert in_bundle == in_script and len(in_bundle) == 1
