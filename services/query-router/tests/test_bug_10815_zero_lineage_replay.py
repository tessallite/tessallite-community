"""Bug-10815 minimised replay, owned by the query router.

Moved from tessallite/tests/unit/test_stabilisation_s6_s8_s9.py (S8-03) for
S8-05. The refusal is raised by ``_fact_group_candidates_for_bound_query`` in
src/semantic/snapshot_resolver.py through ``_composed_refusal``. The product
is not patched; the case stays a known failure (xfail_strict in the retained
evidence). Runs locally from services/query-router; it does not call the live
stabilisation-dev stack.
"""
from __future__ import annotations

from pathlib import Path

from src.semantic.snapshot_resolver import (
    UnsupportedComposedQueryError,
    _composed_refusal,
)

CURRENT = (
    'Model "Budget vs Actual" cannot answer this question: '
    "bound derived expression has zero physical lineage"
)


def test_bug_10815_minimised_replay_keeps_the_same_defect() -> None:
    """Pin the Bug-10815 minimised replay case as a known failure.

    The retained evidence was captured through the stabilisation-dev query
    router as viewer@acme-demo.com. The product was not patched. This test
    asserts the case metadata and the exact error; it does not call the live
    product (evidence file is the harness record, with xfail_strict true).
    """
    import json

    evidence = (
        Path(__file__).resolve().parents[4]
        / "docs"
        / "testing"
        / "evidence"
        / "s8-03-bug-10815-minimised-2026-10-05.json"
    )
    case = json.loads(evidence.read_text())
    exact = (
        'Model "Budget vs Actual" selected semantic program is unavailable: '
        "bound derived expression has zero physical lineage"
    )
    assert case["bug"] == "Bug-10815"
    assert case["disposition"] == "known_failure"
    assert case["xfail_strict"] is True
    assert case["product_patched"] is False
    assert case["discovery_seed"] == (
        "SELECT not_a_tessallite_function() FROM budget_vs_actual"
    )
    # Smallest query that still yields the exact error on explain and execute.
    assert case["minimised_query"] == "SELECT a() FROM budget_vs_actual"
    assert case["exact_error"] == exact
    assert case["model"]["slug"] == "budget_vs_actual"
    assert case["principal"]["email"] == "viewer@acme-demo.com"
    assert case["route"]["protocol"] == "jdbc"
    assert case["route"]["base"].endswith("/query-router")
    assert case["image_digest"].startswith("sha256:")
    assert case["revision"]
    assert case["captured_at_bst"].endswith("BST")
    for route in ("explain", "execute"):
        obs = case["observations"][route]
        assert obs["http_status"] == 422
        assert obs["exact_error"] == exact


def test_bug_10815_retained_error_is_the_owner_refusal_text() -> None:
    """The retained live error's cause is the owner's refusal for this model.

    This binds the replay's cause to the query-router code that produces it;
    the refusal's lead words name no program the caller did not choose
    (Bug-13660). It does not claim the behaviour is correct: Bug-10815 is
    still open.
    """
    refusal = _composed_refusal(
        "Budget vs Actual", "bound derived expression has zero physical lineage"
    )
    assert isinstance(refusal, UnsupportedComposedQueryError)
    assert str(refusal) == CURRENT
