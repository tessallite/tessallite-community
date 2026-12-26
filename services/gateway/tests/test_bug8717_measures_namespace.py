"""Bug-8717: unbracketed Measures spellings are legal MDX.

``[Measures].X``, ``Measures.[X]`` and ``Measures.X`` all mean
``[Measures].[X]``. The calc-member and measure readers match only the
bracketed form, so a calculated member written with an unbracketed operand
came back blank with no error (and ``Measures.[X]`` on an axis was refused by
the parser). The Execute entry now rewrites every spelling to the canonical
form once.

Test escape: every test wrote the bracketed form. Guard: this file. Tier: T2.
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest

from src.dax.xmla_server import _canonical_measures_namespace

_spec = importlib.util.spec_from_file_location(
    "_h9883", pathlib.Path(__file__).parent / "test_bug9883_excel_cube_set_functions.py",
)
h = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(h)


@pytest.mark.parametrize("src, expected", [
    ("[Measures].cost_price*2", "[Measures].[cost_price]*2"),
    ("Measures.[cost_price]", "[Measures].[cost_price]"),
    ("Measures.cost_price", "[Measures].[cost_price]"),
    ("[Measures].[cost_price]", "[Measures].[cost_price]"),
    # member functions / properties are not measure names
    ("[Measures].Members", "[Measures].Members"),
    ("Measures.CurrentMember.Name", "Measures.CurrentMember.Name"),
    ("[Measures].Item(0)", "[Measures].Item(0)"),
    # inside a bracketed name or a string literal: untouched
    ('[Dim].[Measures.x]', '[Dim].[Measures.x]'),
    ('"Measures.x"', '"Measures.x"'),
    ('StrToMember("Measures.x")', 'StrToMember("Measures.x")'),
])
def test_canonical_measures_namespace(src, expected):
    assert _canonical_measures_namespace(src) == expected


def test_canonicalizer_uses_statement_refs_and_preserves_strto_data():
    statement = (
        'SELECT {Measures.X, StrToMember("Measures.Y"), [Measures].Members} '
        'ON 0 FROM [m]'
    )

    assert _canonical_measures_namespace(statement) == (
        'SELECT {[Measures].[X], StrToMember("Measures.Y"), [Measures].Members} '
        'ON 0 FROM [m]'
    )


@pytest.mark.asyncio
async def test_unbracketed_calc_operand_is_evaluated(monkeypatch):
    body, _ = await h._execute(
        f"WITH MEMBER [Measures].[X] AS [Measures].base_amount*2 "
        f"SELECT {{[Measures].[X], Measures.[base_amount]}} ON 0 FROM [{h.CUBE}]",
        monkeypatch,
    )
    assert "Fault" not in body, body
    values = [float(v) for v in h._values(body)]
    base = sum(h._BASE.values())
    assert values == [pytest.approx(base * 2), pytest.approx(base)]
