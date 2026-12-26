"""Characterisation contract for MDX extraction in the gateway.

The corpus (``fixtures/mdx_extraction_corpus.json``) holds the MDX statements the
gateway receives -- Excel pivot, filter, slicer and cube-function shapes plus
every statement the gateway suite sends -- each with the model metadata it is
translated against. For every statement this test records what each extraction
step reads out of it (measures, axes, members, slicers, and the applied-filter
contract: which ``Filter()``/Top-N calls exist and how each one is consumed) and
whether the whole statement is translated or refused.

Lane L18 (Bug-8721, Bug-8941) moves these extraction steps from text patterns
onto the structured MDX parser one at a time. Every step must read the same
thing from the same statement, so any difference from
``fixtures/mdx_extraction_expected.json`` fails here. A deliberate correction is
made by regenerating the expected file and listing the changed entries in the
commit and the issue:

    MDX_CORPUS_REGENERATE=1 pytest tests/test_mdx_extraction_corpus.py
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
from pathlib import Path
from typing import Any, Callable

import pytest

from shared.semantic.hierarchy_resolver import (
    resolve_hierarchy_dimension_map as _build_hierarchy_dimension_map,
)
from src.dax import drillthrough_handler as dt
from src.dax import mdx_execute as mx
from src.dax import xmla_server as xs
from src.dax.ts_mdx_parser import parse_mdx

_FIXTURES = Path(__file__).parent / "fixtures"
_CORPUS = _FIXTURES / "mdx_extraction_corpus.json"
_EXPECTED = _FIXTURES / "mdx_extraction_expected.json"


def _plain(value: Any) -> Any:
    """A JSON-comparable form of an extractor's output."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_plain(v) for v in value)
    if dataclasses.is_dataclass(value):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    slots = getattr(type(value), "__slots__", None)
    if slots:
        return {s: _plain(getattr(value, s, None)) for s in slots}
    return repr(value)


def _run(fn: Callable[[], Any]) -> Any:
    try:
        return {"value": _plain(fn())}
    except Exception as exc:  # the refusal IS the recorded behaviour
        return {"error": f"{type(exc).__name__}: {exc}"}


def _probe(entry: dict[str, Any]) -> dict[str, Any]:
    mdx: str = entry["mdx"]
    model: dict[str, Any] = entry["model"]
    measures_meta = model["measures_meta"]
    dimensions_meta = model["dimensions_meta"]
    hierarchy_meta = model.get("hierarchy_meta") or []
    constants = set(model.get("constant_measure_names") or [])
    measure_names = {m.get("name", "") for m in measures_meta}
    dim_names, level_map, default_map = _build_hierarchy_dimension_map(
        dimensions_meta, hierarchy_meta,
    )
    maps = {
        "hierarchy_level_dim_map": level_map,
        "hierarchy_default_dim_map": default_map,
    }

    out: dict[str, Any] = {}
    out["parse_has_error"] = _run(lambda: parse_mdx(mdx).has_error)

    def _text(fn: Callable[[], str]) -> str:
        try:
            return fn()
        except Exception:
            return ""

    col = _text(lambda: xs._mdx_axis_expr(mdx, 0))
    row = _text(lambda: xs._mdx_axis_expr(mdx, 1))
    where = _text(lambda: xs._mdx_where_expr(mdx))
    axis_text = col + " " + row
    q = lambda name: xs._qi("postgresql", name)  # noqa: E731

    # -- applied-filter contract (Bug-8941) --------------------------------
    out["filter_calls"] = _run(lambda: [
        {"call_span": c.call_span, "cond_span": c.cond_span,
         "cond_text": c.cond_text, "set_text": c.set_text}
        for c in xs._iter_mdx_filter_calls(axis_text)
    ])
    out["value_filter"] = _run(lambda: xs._extract_filter_spec(axis_text, measure_names))
    out["topn"] = _run(lambda: xs._extract_topn_spec(axis_text))
    out["topn_calls"] = _run(
        lambda: xs._count_mdx_function_calls(axis_text, ("TopCount", "BottomCount")),
    )
    label = _run(lambda: xs._translate_label_filter_calls(
        axis_text, dim_names, level_map, default_map, quote_fn=q,
    ))
    out["label_filters"] = label

    def _set_combination() -> str:
        applied = xs._translate_label_filter_calls(
            axis_text, dim_names, level_map, default_map, quote_fn=q,
        )
        xs._assert_label_filters_not_set_combined(axis_text, applied)
        return "ok"

    out["label_set_combination"] = _run(_set_combination)

    # -- measures -----------------------------------------------------------
    out["measure_set"] = _run(lambda: xs._sql_measure_set(
        mdx, axis_text + " " + where, constant_measure_names=constants,
    ))
    out["declared_calc_measures"] = _run(lambda: xs._mdx_declared_calc_measures(mdx))
    out["measure_refs"] = _run(lambda: xs._mdx_measure_refs_any_form(axis_text + " " + where))
    out["info_measures"] = _run(lambda: xs._referenced_info_measures(mdx))
    out["info_measures_only"] = _run(lambda: asyncio.run(
        xs._maybe_resolve_info_measures(mdx, "model", "tenant", "token"),
    ))
    out["drillthrough_measure"] = _run(lambda: dt._extract_measure_name(parse_mdx(mdx)))
    out["execute_measure_names"] = _run(lambda: mx._extract_measure_names(axis_text))
    out["execute_where_measure"] = _run(lambda: mx._parse_where_measure(mdx))

    # -- slicers ------------------------------------------------------------
    out["where_expr"] = {"value": where}
    out["where_filters"] = _run(lambda: xs._mdx_extract_where_filters(where, dim_names, **maps))
    out["subselect_filters"] = _run(
        lambda: xs._mdx_extract_subselect_filters(mdx, dim_names, **maps),
    )

    def _where_audit() -> str:
        filters = xs._mdx_extract_where_filters(where, dim_names, **maps)
        xs._assert_where_members_applied(where, filters, dim_names, **maps)
        return "ok"

    out["where_audit"] = _run(_where_audit)
    out["slicer_translatable"] = _run(lambda: xs._assert_slicer_is_translatable(mdx) or "ok")
    out["execute_where_members"] = _run(lambda: mx._parse_where_dimension_members(mdx))

    # -- axes and members ---------------------------------------------------
    out["axis_exprs"] = {"value": [col, row]}
    out["axis_non_empty"] = _run(
        lambda: [xs._mdx_axis_has_non_empty(mdx, 0), xs._mdx_axis_has_non_empty(mdx, 1)],
    )
    out["axis_dimensions"] = _run(
        lambda: xs._mdx_extract_dimensions(axis_text, dim_names=dim_names, **maps),
    )
    out["axis_member_filters"] = _run(
        lambda: xs._mdx_extract_axis_member_filters(axis_text, dim_names, **maps),
    )

    def _axis_audit() -> str:
        filters = xs._mdx_extract_axis_member_filters(axis_text, dim_names, **maps)
        applied = xs._translate_label_filter_calls(
            axis_text, dim_names, level_map, default_map, quote_fn=q,
        )
        xs._assert_axis_member_references_applied(
            axis_text, filters, dim_names, **maps, translated_label_filters=applied,
        )
        return "ok"

    out["axis_audit"] = _run(_axis_audit)
    out["execute_hierarchies"] = _run(
        lambda: [mx._extract_hierarchies(col), mx._extract_hierarchies(row)],
    )
    out["execute_dimension_properties"] = _run(lambda: mx._parse_dimension_properties(mdx))

    # -- the whole statement ------------------------------------------------
    def _translate() -> str:
        _sql, protocol = xs._mdx_to_sql(
            mdx, measures_meta, dimensions_meta, hierarchy_meta,
            model.get("model_slug") or "", None, constants or None,
        )
        return f"translated:{protocol}"

    out["translation"] = _run(_translate)
    return out


async def _no_trust_values(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {}


def _corpus() -> list[dict[str, Any]]:
    return json.loads(_CORPUS.read_text(encoding="utf-8"))["entries"]


def _actual() -> dict[str, Any]:
    return {entry["id"]: _probe(entry) for entry in _corpus()}


def test_corpus_extraction_matches_recorded_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    # The info-measure path reads trust values over the network; only its
    # decision (which info measures, or "not info-only") is recorded here.
    monkeypatch.setattr(xs, "_fetch_trust_values", _no_trust_values)
    actual = _actual()
    if os.environ.get("MDX_CORPUS_REGENERATE") == "1":
        _EXPECTED.write_text(
            json.dumps(actual, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        pytest.skip("expected outputs regenerated")
    expected = json.loads(_EXPECTED.read_text(encoding="utf-8"))
    assert set(actual) == set(expected), "corpus and recorded outputs list different statements"
    by_id = {e["id"]: e for e in _corpus()}
    diffs = []
    for eid in sorted(actual):
        for step in sorted(set(actual[eid]) | set(expected[eid])):
            if actual[eid].get(step) != expected[eid].get(step):
                diffs.append(
                    f"{eid} {step}\n  mdx: {by_id[eid]['mdx'][:200]}\n"
                    f"  expected: {json.dumps(expected[eid].get(step))[:400]}\n"
                    f"  actual:   {json.dumps(actual[eid].get(step))[:400]}"
                )
    assert not diffs, f"{len(diffs)} extraction differences:\n" + "\n".join(diffs[:40])
