"""Bug-13175: the router's verdict on whether a source orders DAX text keys as DAX does."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from shared.connection_behaviour import PROFILE_CONFIG_KEY, PROFILE_VERSION
from src.api import text_order

_CASELESS = {"case_eq": "1", "text_groups": "2", "text_order": "[10, 9, _x, A, a, a b, ab, b, B, e, é]"}
_BINARY = {"case_eq": "0", "text_groups": "4", "text_order": "[10, 9, A, B, _x, a, a b, ab, b, e, é]"}


def _source(results):
    return SimpleNamespace(id="c1", config={PROFILE_CONFIG_KEY: {"version": PROFILE_VERSION, "results": results}})


def _bound(**types):
    return SimpleNamespace(
        resolved_dimensions=[SimpleNamespace(name=name) for name in types],
        dim_type_by_name=dict(types),
    )


@pytest.fixture
def own(monkeypatch):
    """The column collations schema discovery recorded: names with their own."""
    own: list[str] = []

    async def own_collation_fields(bound, fields, db, source):
        assert source is not None
        return [name for name in fields if name in own]

    import src.routing.cross_connection_parity as parity
    monkeypatch.setattr(parity, "own_collation_fields", own_collation_fields)
    return own


@pytest.mark.parametrize(("profile", "fields", "own_columns", "proven"), [
    (_CASELESS, ["Status"], [], True),
    (_CASELESS, ["status"], [], True),  # the binder's case-insensitive name
    (_BINARY, ["Status"], [], False),  # the measured order is not the DAX order
    (None, ["Status"], [], False),  # never measured
    (_CASELESS, ["Status"], ["Status"], False),  # own column collation: the profile does not describe it
    (_CASELESS, ["Year"], [], False),  # a number column is not ordered as text
    (_CASELESS, ["Region"], [], False),  # not grouped by the statement
])
def test_text_keys_are_proven_only_by_the_source_profile_and_default_collation(own, profile, fields, own_columns, proven):
    own.extend(own_columns)
    source = _source(profile) if profile else SimpleNamespace(id="c1", config={})
    verdict, reason = asyncio.run(text_order.text_order_verdict(
        _bound(Status="text", Year="integer"), fields, None, source,
    ))
    assert verdict is proven, reason
