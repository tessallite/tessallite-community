"""Model health lists a stored Named Query that names a time comparison (Bug-11016).

Which measures a definition names is the query router's answer (its
``/validate`` binding), asked with the caller's own bearer. The model service
does not read the definition's text.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.api._stored_named_query_findings import stored_named_query_findings
from src.api.named_queries import RouterUnavailableError

MODEL_ID = uuid4()
PRIOR_ID, YTD_ID = uuid4(), uuid4()


def _db(variants, stored):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[
        SimpleNamespace(all=lambda: variants), SimpleNamespace(all=lambda: stored),
    ])
    return db


_VARIANTS = [(PRIOR_ID, "revenue_prior_year"), (YTD_ID, "Revenue_YTD")]


@pytest.mark.asyncio
async def test_a_stored_named_query_that_names_a_time_comparison_is_listed():
    db = _db(_VARIANTS, [("monthly", "SELECT m, revenue, revenue_ytd FROM shop GROUP BY m"),
                         ("plain", "SELECT m, revenue FROM shop GROUP BY m")])
    router = AsyncMock(side_effect=[
        {"ok": True, "requested_measures": ["revenue", "revenue_ytd"]},
        {"ok": True, "requested_measures": ["revenue"]},
    ])
    with patch("src.api.named_queries._validate_via_router", router):
        findings = await stored_named_query_findings(db, MODEL_ID, bearer="token")
    assert [(mid, name) for mid, name, _ in findings] == [(YTD_ID, "Revenue_YTD")]
    reason = findings[0][2]
    assert "Named Query 'monthly'" in reason and "'Revenue_YTD'" in reason
    assert "answered from the model each time" in reason
    # The definition is bound by the query router with the caller's bearer.
    assert [call.args for call in router.call_args_list] == [
        (MODEL_ID, "SELECT m, revenue, revenue_ytd FROM shop GROUP BY m", "token"),
        (MODEL_ID, "SELECT m, revenue FROM shop GROUP BY m", "token"),
    ]


@pytest.mark.asyncio
async def test_the_measure_is_the_routers_bound_name_not_a_word_in_the_text():
    """The text mentions a time comparison in a comment and as a column alias;
    the router binds only an ordinary measure, so nothing is listed."""
    db = _db(_VARIANTS, [("q", "SELECT m, revenue AS revenue_prior_year FROM shop GROUP BY m")])
    router = AsyncMock(return_value={"ok": True, "requested_measures": ["revenue"]})
    with patch("src.api.named_queries._validate_via_router", router):
        assert await stored_named_query_findings(db, MODEL_ID, bearer="token") == []


@pytest.mark.asyncio
async def test_nothing_is_asked_without_a_bearer_or_without_time_comparisons():
    router = AsyncMock()
    with patch("src.api.named_queries._validate_via_router", router):
        assert await stored_named_query_findings(_db(_VARIANTS, []), MODEL_ID, bearer=None) == []
        assert await stored_named_query_findings(_db([], []), MODEL_ID, bearer="token") == []
    assert not router.called


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RouterUnavailableError("down"), ValueError("does not bind")])
async def test_a_definition_the_router_cannot_bind_is_left_to_its_own_check(failure):
    db = _db(_VARIANTS, [("broken", "SELECT nothing FROM shop"),
                         ("monthly", "SELECT m, revenue_prior_year FROM shop GROUP BY m")])
    router = AsyncMock(side_effect=[failure, {"requested_measures": ["revenue_prior_year"]}])
    with patch("src.api.named_queries._validate_via_router", router):
        findings = await stored_named_query_findings(db, MODEL_ID, bearer="token")
    assert [name for _, name, _ in findings] == ["revenue_prior_year"]
