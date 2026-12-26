"""Bug-10596: draft KPIs and named sets carry a ``[draft]`` badge in the
agent's catalogue lines, like certified and shared objects carry theirs, so
the planner can tell an uncertified object from an endorsed one."""
from __future__ import annotations

import dataclasses
import uuid

from src.prompt.assembler import _KpiInfo, _NamedSetInfo, _format_model_layer

from tests.test_bug10270_persona_scoped_prompt import _profile


def _with_statuses(kpi_status: str, set_status: str):
    p = _profile()
    kpis = [
        _KpiInfo(id=uuid.uuid4(), name="rev_kpi", display_name="Revenue KPI",
                 description=None, certification_status=kpi_status,
                 expression=None, value_measure_id=None),
    ]
    sets = [
        _NamedSetInfo(id=uuid.uuid4(), name="top_regions", display_name=None,
                      description=None, certification_status=set_status,
                      builder_definition=None),
    ]
    return dataclasses.replace(p, kpis=kpis, named_sets=sets)


def _line(text: str, label: str) -> str:
    return next(line for line in text.splitlines() if line.strip().startswith(f"- {label} "))


def test_draft_kpi_and_named_set_lines_carry_the_draft_badge():
    text = _format_model_layer([_with_statuses("draft", "draft")])
    assert "[draft]" in _line(text, "Revenue KPI")
    assert "[draft]" in _line(text, "top_regions")


def test_certified_and_shared_badges_are_unchanged():
    text = _format_model_layer([_with_statuses("certified", "shared")])
    assert "[certified]" in _line(text, "Revenue KPI")
    assert "[shared]" in _line(text, "top_regions")
