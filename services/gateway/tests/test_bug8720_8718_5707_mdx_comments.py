"""Bug-8720 / Bug-8718 / Bug-5707: a name that appears only inside an MDX
comment must not count as used.

The Execute handler reads the statement with many text scanners (requested
measures, KPI goal members, named-set references). Only LEADING comments were
removed, so a measure, KPI goal or saved set mentioned in a later comment was
treated as requested: a valid query was refused ("not available to this
persona", "KPI goal ... with a dimension breakdown", hidden named set). The
statement's comments are now blanked once at the Execute entry
(``mdx_execute._mdx_strip_literals_and_comments(..., comments_only=True)``).

Driven through the real ``_handle_execute`` with the Bug-9883 fakes.
Test escape: comment tests covered leading comments and MEMBER counting only.
Guard: this file. Tier: T2.
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest

from src.dax import xmla_server
from src.dax.mdx_execute import _mdx_strip_literals_and_comments

_spec = importlib.util.spec_from_file_location(
    "_h9883", pathlib.Path(__file__).parent / "test_bug9883_excel_cube_set_functions.py",
)
h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h)
CUBE, W = h.CUBE, h.W


def test_comments_only_mode_keeps_names_and_strings():
    text = 'SELECT {[a//b], "x--y"} /* [Measures].[Z] */ ON 0 -- [Q]\nFROM [c]'
    out = _mdx_strip_literals_and_comments(text, comments_only=True)
    assert len(out) == len(text)
    assert "[a//b]" in out and '"x--y"' in out
    assert "[Measures].[Z]" not in out and "[Q]" not in out
    assert out.split() == ["SELECT", '{[a//b],', '"x--y"}', "ON", "0", "FROM", "[c]"]


@pytest.mark.asyncio
@pytest.mark.parametrize("comment", [
    "/* [Measures].[no_such_measure] */",
    "/* outer /* 内 [Measures].[no_such_measure] */ tail */",
])
async def test_measure_named_only_in_a_comment_is_not_requested(monkeypatch, comment):
    body, sqls = await h._execute(
        f"SELECT {{[Measures].[base_amount] {comment}}} "
        f"ON 0 FROM [{CUBE}]",
        monkeypatch,
    )
    assert "Fault" not in body, body
    assert "no_such_measure" not in " ".join(sqls)


@pytest.mark.asyncio
async def test_unterminated_nested_comment_refuses_the_statement(monkeypatch):
    body, sqls = await h._execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CUBE}] /* outer /* closed */",
        monkeypatch,
    )
    assert "Fault" in body and "could not be parsed" in body
    assert not sqls


@pytest.mark.asyncio
async def test_kpi_goal_named_only_in_a_comment_is_not_requested_bug8718(monkeypatch):
    async def fake_kpis(*a, **kw):
        return [{"id": "k1", "name": "Revenue", "target_value": 100.0,
                 "measure_id": "m1"}]

    monkeypatch.setattr(xmla_server, "get_model_kpis", fake_kpis)
    monkeypatch.setattr(xmla_server, "filter_kpis_for_native_xmla", lambda k, m: k)
    monkeypatch.setattr(xmla_server, "kpi_goal_static_value", lambda k, m: "100")
    statement = (
        f"SELECT {{[Measures].[base_amount] /* [Measures].[Revenue Goal] */}} ON 0, "
        f"NON EMPTY {{{W}.Members}} ON 1 FROM [{CUBE}]"
    )
    body, _ = await h._execute(statement, monkeypatch)
    assert "KPI goal member" not in body, body
    assert "Fault" not in body, body


@pytest.mark.asyncio
async def test_hidden_named_set_mentioned_only_in_a_comment_is_not_refused_bug5707(
    monkeypatch,
):
    monkeypatch.setattr(h, "_NAMED_SETS", [{**h._NAMED_SETS[0], "persona_visible": False}])
    body, _ = await h._execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CUBE}] "
        f"// was {h.SET}",
        monkeypatch,
    )
    assert "not available in this perspective" not in body, body
    assert "Fault" not in body, body


def test_named_set_name_inside_a_string_literal_is_data_bug5707():
    """A set name inside a double-quoted literal (or inside another [name])
    is neither a reference nor rewritten; a real reference still is."""
    sets = [{"name": "TopC", "expression": "{[c].[c].&[A]}"}]
    stmt = (
        'WITH MEMBER [Measures].[L] AS \'"TopC"\' '
        'SELECT {[Measures].[L]} ON 0, {[c].[c].[x TopC y]} ON 1 FROM [m]'
    )
    assert xmla_server._inline_named_sets(stmt, sets) == stmt
    assert xmla_server._mdx_references_named_set(stmt, "TopC") is False
    real = "SELECT {[Measures].[a]} ON 0, {TopC} ON 1 FROM [m]"
    assert "{{[c].[c].&[A]}}" in xmla_server._inline_named_sets(real, sets)
    assert xmla_server._mdx_references_named_set(real, "TopC") is True
