"""Bug-9454: the WHERE slicer grammar accepted meaningless text such as
``(,)``, ``(:)``, ``(* 2)`` and ``(1 2 3)`` (it could not change numbers: the
security audit re-reads the raw text, but it should be a clear parse error),
and ``WHERE (([geo].[geo].&[US]))`` listed the same member twice.

The where_tuple rule is now a comma-separated list of operand/operator items
(rebuilt ``mdx.so``), and the member walker records each member once.
Test escape: grammar tests only covered valid slicers. Guard: this file.
Tier: T1.
"""
from __future__ import annotations

import pytest

from src.dax.ts_mdx_parser import parse_mdx
from src.dax.xmla_server import _parse_mdx_for_execute

_BASE = "SELECT {[Measures].[Amount]} ON 0 FROM [demo] WHERE "


@pytest.mark.parametrize("where", ["(,)", "(:)", "(* 2)", "(1 2 3)",
                                   "([geo].[geo].&[US],)"])
def test_meaningless_slicer_is_refused(where):
    with pytest.raises(ValueError):
        _parse_mdx_for_execute(_BASE + where)


@pytest.mark.parametrize("where", [
    "([geo].[geo].&[US])",
    "([geo].[geo].&[US], [Measures].[Amount])",
    "({[geo].[geo].&[US], [geo].[geo].&[DE]})",
    "(([geo].[geo].&[US]), ([time].[time].&[2024]))",
    "(KPIValue(\"Revenue\"))",
    "(@region)",
    "([time].[time].&[2023]:[time].[time].&[2024])",
    "([Measures].[Amount] * 2)",
    "(-5)",
])
def test_valid_slicers_still_parse(where):
    parsed = _parse_mdx_for_execute(_BASE + where)
    assert parsed is not None


def test_nested_paren_member_listed_once():
    parsed = parse_mdx(_BASE + "(([geo].[geo].&[US]))")
    assert len(parsed.where_members) == 1
